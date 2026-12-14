"""Unit tests for Wave 5 world-builder blueprint tools, route alias persistence,
and URL-to-Gym Hybrid overlay brief injection."""

from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from fi.alk.harness import build
from fi.alk.harness.contract import AgentContract, SurfaceNeeds, SurfaceSite
from fi.alk.harness.url_gym.blueprint import (
    DesignTokens,
    Exchange,
    InteractionFlow,
    MutationProbe,
    OpenApiDigest,
    Origin,
    SiteBlueprint,
    StateCapture,
    VolatileRules,
)
from fi.alk.harness.world import tools as world_tools_mod


def _published_names(server: Any) -> list[str]:
    instance = server.get("instance") if isinstance(server, dict) else server
    tool_list = (
        getattr(instance, "_tool_list", None) or getattr(instance, "tools", None) or ()
    )
    return sorted(t.name for t in tool_list)


def _tool_by_name(server: Any, name: str) -> Any:
    instance = server.get("instance") if isinstance(server, dict) else server
    tool_list = (
        getattr(instance, "_tool_list", None) or getattr(instance, "tools", None) or ()
    )
    for t in tool_list:
        if t.name == name:
            return t
    raise AssertionError(f"tool {name!r} not found in {[t.name for t in tool_list]}")


def _browser_contract(*, mode: str = "simulated") -> AgentContract:
    return AgentContract(
        agent="shop_bot",
        one_liner="Manages storefront cart and orders.",
        modality="chat",
        environment_needs=["browser"],
        surface=SurfaceNeeds(
            sites=[
                SurfaceSite(
                    name="Shop",
                    purpose="E-commerce storefront",
                    host="shop.test",
                    mode=mode,  # type: ignore[arg-type]
                    key_flows=["add_to_cart", "get_cart"],
                )
            ]
        ),
        tools=[],
        data_schema={"cart_items": {"id": "text", "sku": "text", "qty": "integer"}},
        real_use_cases=["Add an item to the cart and inspect cart totals"],
    )


def _sample_blueprint(bp_dir: Path | None = None) -> SiteBlueprint:
    req_ref = "bodies/add_cart_req.json"
    resp_ref = "bodies/add_cart_resp.json"
    big_resp_ref = "bodies/big_catalog_resp.json"
    if bp_dir is not None:
        bodies_dir = bp_dir / "bodies"
        bodies_dir.mkdir(parents=True, exist_ok=True)
        (bodies_dir / "add_cart_req.json").write_text(
            json.dumps({"sku": "SKU-100", "qty": 2}), encoding="utf-8"
        )
        (bodies_dir / "add_cart_resp.json").write_text(
            json.dumps({"items": [{"sku": "SKU-100", "qty": 2}], "total_cents": 2998}),
            encoding="utf-8",
        )
        (bodies_dir / "big_catalog_resp.json").write_text(
            json.dumps(
                {
                    "catalog": [
                        {"sku": f"SKU-{i}", "name": "x" * 60, "price": i * 100}
                        for i in range(40)
                    ],
                    "currency": "USD",
                }
            ),
            encoding="utf-8",
        )

    return SiteBlueprint(
        target_url="https://shop.example.com/",
        canonical_slug="shop",
        capture_epoch_ms=1700000000000,
        prng_seed=42,
        origins=(
            Origin(host="shop.example.com", scheme="https", port=443),
            Origin(host="cdn.shop.example.com", scheme="https", port=443),
        ),
        states=(
            StateCapture(
                id=0,
                url="https://shop.example.com/",
                path_template="/",
                title="Home",
                dhash="0000000000000000",
            ),
            StateCapture(
                id=1,
                url="https://shop.example.com/cart",
                path_template="/cart",
                title="Cart",
                dhash="00000000000000ff",
            ),
            StateCapture(
                id=2,
                url="https://shop.example.com/checkout",
                path_template="/checkout",
                title="Checkout",
                dhash="000000000000ff00",
            ),
        ),
        exchanges=(
            Exchange(
                id=0,
                method="GET",
                url="https://shop.example.com/api/catalog?page=1",
                origin="https://shop.example.com",
                path="/api/catalog",
                query=(("page", "1"),),
                status=200,
                mime="application/json",
                resp_body_ref=big_resp_ref,
            ),
            Exchange(
                id=1,
                method="GET",
                url="https://shop.example.com/api/cart",
                origin="https://shop.example.com",
                path="/api/cart",
                status=200,
                mime="application/json",
                resp_body_ref=resp_ref,
            ),
            Exchange(
                id=2,
                method="POST",
                url="https://shop.example.com/api/cart/items",
                origin="https://shop.example.com",
                path="/api/cart/items",
                status=201,
                mime="application/json",
                req_body_ref=req_ref,
                resp_body_ref=resp_ref,
            ),
            Exchange(
                id=3,
                method="DELETE",
                url="https://shop.example.com/api/cart/items/123",
                origin="https://shop.example.com",
                path="/api/cart/items/123",
                status=200,
                mime="application/json",
            ),
        ),
        flows=(
            InteractionFlow(
                id="flow-add-cart",
                seed="Add SKU-100 to cart",
                steps=({"action": "click", "selector": "#add-sku-100"},),
                url_before="https://shop.example.com/",
                url_after="https://shop.example.com/cart",
                exchanges=(2, 1),
                dom_diff={"added": ["#cart-badge"]},
            ),
            InteractionFlow(
                id="flow-checkout",
                seed="Open checkout",
                steps=({"action": "click", "selector": "#checkout"},),
                url_before="https://shop.example.com/cart",
                url_after="https://shop.example.com/checkout",
                exchanges=(1,),
            ),
        ),
        mutations=(
            MutationProbe(
                method="POST",
                url="https://shop.example.com/api/cart/items",
                origin="https://shop.example.com",
                path="/api/cart/items",
                content_type="application/json",
                req_body_ref=req_ref,
                response_observed=True,
                status=201,
                resp_body_ref=resp_ref,
                state_id=0,
            ),
            MutationProbe(
                method="POST",
                url="https://shop.example.com/api/orders",
                origin="https://shop.example.com",
                path="/api/orders",
                content_type="application/json",
                response_observed=False,
                state_id=2,
            ),
        ),
        volatile_params=VolatileRules(
            volatile_params=("_ts",),
            volatile_headers=("x-request-id",),
        ),
        design_tokens=DesignTokens(
            palette=("#111111", "#ffffff"),
            fonts=("Inter",),
            spacing=("8px", "16px"),
            landmarks={"header": {"role": "banner"}},
        ),
        spa_fallback_prefixes=("/cart", "/checkout"),
        realtime_required=False,
        openapi=OpenApiDigest(
            title="Shop API",
            version="1.0.0",
            servers=("https://shop.example.com",),
            operations=(
                {"method": "POST", "path": "/api/cart/items", "operationId": "addCartItem"},
                {"method": "GET", "path": "/api/cart", "operationId": "getCart"},
            ),
            schemas={"Cart": {"type": "object"}},
        ),
        truncated=False,
    )


def _write_valid_replay_world(dest: Path, *, host: str = "shop.test") -> Path:
    dest.mkdir(parents=True, exist_ok=True)
    site_dir = dest / "site"
    site_dir.mkdir(parents=True, exist_ok=True)
    (site_dir / "index.html").write_text(
        "<!doctype html><html><body><h1>Shop</h1></body></html>\n",
        encoding="utf-8",
    )
    (dest / "site.json").write_text(
        json.dumps(
            {
                "host": host,
                "name": "Shop",
                "kind": "Replay",
                "version": "1",
                "pages": ["/"],
                "seed_label": "shop",
                "reset_method": "database",
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    replay_dir = dest / "replay"
    replay_dir.mkdir(parents=True, exist_ok=True)
    index_path = replay_dir / "index.sqlite"
    conn = sqlite3.connect(index_path)
    try:
        conn.execute("CREATE TABLE exchanges (id INTEGER PRIMARY KEY)")
        conn.execute("CREATE TABLE spa_shells (id INTEGER PRIMARY KEY)")
        conn.execute("CREATE TABLE stubs (id INTEGER PRIMARY KEY)")
        conn.commit()
    finally:
        conn.close()
    pack_path = replay_dir / "blobs.pack"
    pack_path.write_bytes(b"")

    index_sha = hashlib.sha256(index_path.read_bytes()).hexdigest()
    pack_sha = hashlib.sha256(pack_path.read_bytes()).hexdigest()
    manifest_path = replay_dir / "manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "schema_version": "alk.replay-archive.v1",
                "canonical_host": host,
                "index_sha256": index_sha,
                "pack_sha256": pack_sha,
                "origins": [{"host": host, "scheme": "https", "port": 443}],
                "csp": {
                    "origins": [f"https://{host}"],
                    "script_hashes": [],
                    "style_hashes": [],
                },
                "custom_preserved_key": "keep-me",
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    return manifest_path


def test_inspect_blueprint_sections_and_pagination(tmp_path: Path) -> None:
    dest = tmp_path / "world"
    bp_dir = dest / "blueprint"
    bp_dir.mkdir(parents=True)
    bp = _sample_blueprint(bp_dir)
    (bp_dir / "blueprint.json").write_text(bp.model_dump_json(indent=2), encoding="utf-8")

    server, _world = world_tools_mod.world_tools(_browser_contract(), dest)
    inspect = _tool_by_name(server, "inspect_blueprint")

    # summary
    res = asyncio.run(inspect.handler({"section": "summary"}))
    assert not res.get("is_error"), res
    summary = json.loads(res["content"][0]["text"])
    assert summary["target_url"] == "https://shop.example.com/"
    assert summary["canonical_slug"] == "shop"
    assert summary["capture_epoch_ms"] == 1700000000000
    assert summary["counts"] == {
        "origins": 2,
        "states": 3,
        "exchanges": 4,
        "flows": 2,
        "mutations": 2,
    }
    assert summary["spa_fallback_prefixes"] == ["/cart", "/checkout"]
    assert summary["realtime_required"] is False
    assert summary["truncated"] is False
    assert summary["has_openapi"] is True

    # origins
    res = asyncio.run(inspect.handler({"section": "origins"}))
    assert not res.get("is_error"), res
    origins = json.loads(res["content"][0]["text"])
    assert origins["total"] == 2
    assert origins["next_cursor"] is None
    assert [o["host"] for o in origins["items"]] == [
        "shop.example.com",
        "cdn.shop.example.com",
    ]

    # states with pagination
    page1 = json.loads(
        asyncio.run(inspect.handler({"section": "states", "cursor": 0, "limit": 2}))[
            "content"
        ][0]["text"]
    )
    assert page1["total"] == 3
    assert page1["cursor"] == 0
    assert page1["limit"] == 2
    assert page1["next_cursor"] == 2
    assert [s["path_template"] for s in page1["items"]] == ["/", "/cart"]

    page2 = json.loads(
        asyncio.run(inspect.handler({"section": "states", "cursor": 2, "limit": 2}))[
            "content"
        ][0]["text"]
    )
    assert page2["next_cursor"] is None
    assert [s["path_template"] for s in page2["items"]] == ["/checkout"]

    # limit clamping (1..25)
    clamped_high = json.loads(
        asyncio.run(inspect.handler({"section": "states", "limit": 999}))["content"][0][
            "text"
        ]
    )
    assert clamped_high["limit"] == 25
    clamped_low = json.loads(
        asyncio.run(inspect.handler({"section": "states", "limit": 0}))["content"][0][
            "text"
        ]
    )
    assert clamped_low["limit"] == 1
    assert len(clamped_low["items"]) == 1

    # exchanges with compact JSON previews capped <= 512 chars
    ex_doc = json.loads(
        asyncio.run(inspect.handler({"section": "exchanges", "cursor": 0, "limit": 10}))[
            "content"
        ][0]["text"]
    )
    assert ex_doc["total"] == 4
    big_ex = ex_doc["items"][0]
    assert big_ex["path"] == "/api/catalog"
    assert big_ex["query"] == [["page", "1"]]
    assert "resp_body_preview" in big_ex
    assert set(big_ex["resp_body_preview"]["keys"]) == {"catalog", "currency"}
    assert len(json.dumps(big_ex["resp_body_preview"])) <= 512

    add_ex = ex_doc["items"][2]
    assert add_ex["method"] == "POST"
    assert set(add_ex["req_body_preview"]["keys"]) == {"sku", "qty"}
    assert set(add_ex["resp_body_preview"]["keys"]) == {"items", "total_cents"}

    # flows & mutations
    flows_doc = json.loads(
        asyncio.run(inspect.handler({"section": "flows"}))["content"][0]["text"]
    )
    assert flows_doc["total"] == 2
    assert flows_doc["items"][0]["id"] == "flow-add-cart"
    assert flows_doc["items"][0]["dom_diff_keys"] == ["added"]

    muts_doc = json.loads(
        asyncio.run(inspect.handler({"section": "mutations"}))["content"][0]["text"]
    )
    assert muts_doc["total"] == 2
    assert muts_doc["items"][0]["path"] == "/api/cart/items"
    assert "req_body_preview" in muts_doc["items"][0]

    # endpoints (mutation_endpoints + overlay_reads) + pagination
    ep_page1 = json.loads(
        asyncio.run(inspect.handler({"section": "endpoints", "cursor": 0, "limit": 2}))[
            "content"
        ][0]["text"]
    )
    assert ep_page1["total_mutation_endpoints"] == 3
    assert ep_page1["total_overlay_reads"] == 1
    assert ep_page1["overlay_reads"] == ["GET /api/cart"]
    assert ep_page1["next_cursor"] == 2

    ep_all = json.loads(
        asyncio.run(inspect.handler({"section": "endpoints", "cursor": 0, "limit": 10}))[
            "content"
        ][0]["text"]
    )
    assert ep_all["next_cursor"] is None
    assert ep_all["mutation_endpoints"] == [
        "DELETE /api/cart/items/{id}",
        "POST /api/cart/items",
        "POST /api/orders",
    ]
    assert ep_all["overlay_reads"] == ["GET /api/cart"]

    # dict sections: volatile_params, design_tokens, openapi
    vol = json.loads(
        asyncio.run(inspect.handler({"section": "volatile_params"}))["content"][0][
            "text"
        ]
    )
    assert vol["volatile_params"] == ["_ts"]
    assert vol["volatile_headers"] == ["x-request-id"]

    tokens = json.loads(
        asyncio.run(inspect.handler({"section": "design_tokens"}))["content"][0]["text"]
    )
    assert tokens["palette"] == ["#111111", "#ffffff"]
    assert tokens["fonts"] == ["Inter"]

    openapi = json.loads(
        asyncio.run(inspect.handler({"section": "openapi", "limit": 1}))["content"][0][
            "text"
        ]
    )
    assert openapi["present"] is True
    assert openapi["title"] == "Shop API"
    assert openapi["schema_names"] == ["Cart"]
    assert len(openapi["operations"]) == 1
    assert openapi["next_cursor"] == 1


def test_inspect_blueprint_parent_and_generic_harness_locations(tmp_path: Path) -> None:
    bp = _sample_blueprint()

    # destination.parent / "blueprint" / "blueprint.json"
    run_a = tmp_path / "run_a"
    dest_a = run_a / "world"
    (run_a / "blueprint").mkdir(parents=True)
    (run_a / "blueprint" / "blueprint.json").write_text(
        bp.model_dump_json(), encoding="utf-8"
    )
    server_a, _ = world_tools_mod.world_tools(_browser_contract(), dest_a)
    res_a = asyncio.run(
        _tool_by_name(server_a, "inspect_blueprint").handler({"section": "summary"})
    )
    assert not res_a.get("is_error"), res_a
    assert json.loads(res_a["content"][0]["text"])["canonical_slug"] == "shop"

    # destination.parent / "generic-harness" / "blueprint" / "blueprint.json"
    run_b = tmp_path / "run_b"
    dest_b = run_b / "world"
    (run_b / "generic-harness" / "blueprint").mkdir(parents=True)
    (run_b / "generic-harness" / "blueprint" / "blueprint.json").write_text(
        bp.model_dump_json(), encoding="utf-8"
    )
    server_b, _ = world_tools_mod.world_tools(_browser_contract(), dest_b)
    res_b = asyncio.run(
        _tool_by_name(server_b, "inspect_blueprint").handler({"section": "summary"})
    )
    assert not res_b.get("is_error"), res_b
    assert json.loads(res_b["content"][0]["text"])["canonical_slug"] == "shop"


def test_inspect_blueprint_errors_and_symlink_escape_rejected(tmp_path: Path) -> None:
    dest = tmp_path / "world"
    dest.mkdir()
    server, _ = world_tools_mod.world_tools(_browser_contract(), dest)
    inspect = _tool_by_name(server, "inspect_blueprint")

    # Missing blueprint
    missing = asyncio.run(inspect.handler({"section": "summary"}))
    assert missing.get("is_error")
    assert "blueprint_missing" in missing["content"][0]["text"]

    # Unknown section
    bad_section = asyncio.run(inspect.handler({"section": "unknown_section"}))
    assert bad_section.get("is_error")
    assert "blueprint_invalid_section" in bad_section["content"][0]["text"]

    # Negative cursor
    bad_cursor = asyncio.run(inspect.handler({"section": "states", "cursor": -1}))
    assert bad_cursor.get("is_error")
    assert "blueprint_invalid_cursor" in bad_cursor["content"][0]["text"]

    # Symlink file pointing outside destination
    outside = tmp_path / "outside.json"
    outside.write_text(_sample_blueprint().model_dump_json(), encoding="utf-8")
    bp_dir = dest / "blueprint"
    bp_dir.mkdir()
    (bp_dir / "blueprint.json").symlink_to(outside)

    escaped_file = asyncio.run(inspect.handler({"section": "summary"}))
    assert escaped_file.get("is_error")
    assert "blueprint_symlink_escape" in escaped_file["content"][0]["text"]

    # Symlink directory pointing outside destination
    (bp_dir / "blueprint.json").unlink()
    bp_dir.rmdir()
    outside_dir = tmp_path / "outside_bp"
    outside_dir.mkdir()
    (outside_dir / "blueprint.json").write_text(
        _sample_blueprint().model_dump_json(), encoding="utf-8"
    )
    bp_dir.symlink_to(outside_dir)

    escaped_dir = asyncio.run(inspect.handler({"section": "summary"}))
    assert escaped_dir.get("is_error")
    assert "blueprint_symlink_escape" in escaped_dir["content"][0]["text"]


def test_save_route_aliases_write_overlay_and_save_site_validation(
    tmp_path: Path,
) -> None:
    dest = tmp_path / "hybrid_world"
    manifest_path = _write_valid_replay_world(dest, host="shop.test")

    server, world = world_tools_mod.world_tools(_browser_contract(), dest)
    world.handlers["add_to_cart"] = (
        "def handle(args, db):\n    return {'items': [], 'total_cents': 0}\n"
    )
    world.handlers["get_cart"] = (
        "def handle(args, db):\n    return {'items': [], 'total_cents': 0}\n"
    )

    save_aliases = _tool_by_name(server, "save_route_aliases")
    save_site = _tool_by_name(server, "save_site")

    # Reject unknown tool without writing write_overlay
    bad_tool = asyncio.run(
        save_aliases.handler(
            {
                "routes": [
                    {
                        "method": "POST",
                        "path_template": "/api/cart/items",
                        "tool": "nonexistent_tool",
                    }
                ]
            }
        )
    )
    assert bad_tool.get("is_error")
    assert "route_aliases_invalid" in bad_tool["content"][0]["text"]
    assert "write_overlay" not in json.loads(manifest_path.read_text(encoding="utf-8"))

    # Reject /healthz collision
    bad_healthz = asyncio.run(
        save_aliases.handler(
            {
                "routes": [
                    {
                        "method": "GET",
                        "path_template": "/healthz",
                        "tool": "get_cart",
                    }
                ]
            }
        )
    )
    assert bad_healthz.get("is_error")
    assert "route_aliases_invalid" in bad_healthz["content"][0]["text"]

    # Reject POST /api/{tool} collision (both literal and parameterized shadowing)
    for bad_path in ("/api/add_to_cart", "/api/{tool_name}"):
        bad_api = asyncio.run(
            save_aliases.handler(
                {
                    "routes": [
                        {
                            "method": "POST",
                            "path_template": bad_path,
                            "tool": "add_to_cart",
                        }
                    ]
                }
            )
        )
        assert bad_api.get("is_error"), f"expected collision refusal for {bad_path!r}"
        assert "route_aliases_invalid" in bad_api["content"][0]["text"]

    # Valid routes written to replay/manifest.json write_overlay preserving other fields
    ok_res = asyncio.run(
        save_aliases.handler(
            {
                "routes": [
                    {
                        "method": "POST",
                        "path_template": "/api/cart/items",
                        "tool": "add_to_cart",
                        "args": {"sku": {"kind": "json", "ref": "sku"}},
                        "response": "tool_result",
                        "status_ok": 201,
                    },
                    {
                        "method": "GET",
                        "path_template": "/api/cart",
                        "tool": "get_cart",
                        "response": "tool_result",
                    },
                ]
            }
        )
    )
    assert not ok_res.get("is_error"), ok_res
    assert "write_overlay" in ok_res["content"][0]["text"]

    updated_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert updated_manifest["custom_preserved_key"] == "keep-me"
    assert updated_manifest["schema_version"] == "alk.replay-archive.v1"
    assert len(updated_manifest["write_overlay"]) == 2
    assert not (dest / "site_routes.json").exists()

    # save_site passes when referenced handlers exist
    site_ok = asyncio.run(save_site.handler({}))
    assert not site_ok.get("is_error"), site_ok

    # Removing a referenced handler causes save_site to fail loud via _check_site_routes
    del world.handlers["add_to_cart"]
    site_fail = asyncio.run(save_site.handler({}))
    assert site_fail.get("is_error")
    assert "environment_site_routes_invalid" in site_fail["content"][0]["text"]


def test_save_route_aliases_site_routes_track_b_and_save_site_validation(
    tmp_path: Path,
) -> None:
    dest = tmp_path / "clone_world"
    dest.mkdir()
    server, world = world_tools_mod.world_tools(_browser_contract(), dest)
    world.handlers["add_to_cart"] = (
        "def handle(args, db):\n    return {'added': True}\n"
    )
    world.handlers["get_cart"] = (
        "def handle(args, db):\n    return {'items': []}\n"
    )

    save_aliases = _tool_by_name(server, "save_route_aliases")
    scaffold = _tool_by_name(server, "scaffold_site")
    save_site = _tool_by_name(server, "save_site")

    # Explicit write_overlay without replay/manifest.json fails cleanly
    missing_manifest = asyncio.run(
        save_aliases.handler(
            {
                "target": "write_overlay",
                "routes": [
                    {
                        "method": "GET",
                        "path_template": "/api/cart",
                        "tool": "get_cart",
                    }
                ],
            }
        )
    )
    assert missing_manifest.get("is_error")
    assert "replay_manifest_missing" in missing_manifest["content"][0]["text"]

    # Auto target without replay/manifest.json writes site_routes.json
    res = asyncio.run(
        save_aliases.handler(
            {
                "routes": [
                    {
                        "method": "POST",
                        "path_template": "/api/cart/items",
                        "tool": "add_to_cart",
                        "args": {"sku": {"kind": "json", "ref": "sku"}},
                    },
                    {
                        "method": "GET",
                        "path_template": "/api/cart",
                        "tool": "get_cart",
                    },
                ]
            }
        )
    )
    assert not res.get("is_error"), res
    routes_path = dest / "site_routes.json"
    assert routes_path.is_file()
    saved_doc = json.loads(routes_path.read_text(encoding="utf-8"))
    assert isinstance(saved_doc.get("routes"), list)
    assert len(saved_doc["routes"]) == 2

    # Scaffold and validate site_routes.json through save_site
    assert not asyncio.run(
        scaffold.handler({"name": "Shop", "host": "shop.test"})
    ).get("is_error")
    assert not asyncio.run(save_site.handler({})).get("is_error")

    # Removing handler referenced by site_routes.json fails save_site loud
    del world.handlers["get_cart"]
    # Keep site/app.js clean of /api/get_cart so _check_site_routes is the gate triggered
    (dest / "site" / "app.js").write_text(
        'async function add(){ return fetch("/api/add_to_cart", {method: "POST"}); }\n',
        encoding="utf-8",
    )
    site_fail = asyncio.run(save_site.handler({}))
    assert site_fail.get("is_error")
    assert "environment_site_routes_invalid" in site_fail["content"][0]["text"]


def test_build_open_stage_hybrid_brief_and_site_tool_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fi.alk.harness.world import workspace

    monkeypatch.setattr(workspace, "available", lambda: "")
    contract = _browser_contract(mode="simulated")

    # 1. Non-hybrid simulated site brief does NOT include Hybrid overlay instructions
    sim_dest = tmp_path / "sim_world"
    sim_stage, _ = build.open_stage(contract, out=sim_dest)
    assert "URL-to-Gym Hybrid Overlay World" not in sim_stage.spec.system_prompt
    assert "save_route_aliases" not in sim_stage.spec.system_prompt
    sim_server = sim_stage.spec.servers[world_tools_mod.WORLD_SERVER]
    assert _published_names(sim_server) == sorted(
        [*world_tools_mod.TOOL_NAMES, *world_tools_mod.SITE_TOOL_NAMES]
    )
    assert "inspect_blueprint" in world_tools_mod.SITE_TOOL_NAMES
    assert "save_route_aliases" in world_tools_mod.SITE_TOOL_NAMES

    # 2. Hybrid world (replay/manifest.json + blueprint.json) injects Hybrid brief
    hybrid_dest = tmp_path / "hybrid_world"
    _write_valid_replay_world(hybrid_dest, host="shop.test")
    bp_dir = hybrid_dest / "blueprint"
    bp_dir.mkdir(parents=True)
    (bp_dir / "blueprint.json").write_text(
        _sample_blueprint().model_dump_json(), encoding="utf-8"
    )
    hybrid_stage, _ = build.open_stage(contract, out=hybrid_dest)
    prompt = hybrid_stage.spec.system_prompt
    assert "URL-to-Gym Hybrid Overlay World" in prompt
    assert "inspect_blueprint" in prompt
    assert "overlay_reads" in prompt
    assert "write_site_handler" in prompt
    assert "save_route_aliases" in prompt
    assert "write_overlay" in prompt
    assert "browser_*" in prompt
    hybrid_server = hybrid_stage.spec.servers[world_tools_mod.WORLD_SERVER]
    assert _published_names(hybrid_server) == sorted(
        [*world_tools_mod.TOOL_NAMES, *world_tools_mod.SITE_TOOL_NAMES]
    )
