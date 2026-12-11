"""End-to-end tests for Hybrid overlay dispatch, auto-loading, reset, and `overlay_reads`."""

from __future__ import annotations

import json
import os
import sqlite3
import time
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
from starlette.testclient import TestClient

from fi.alk.harness.bindings import BoundResult, operation_problems
from fi.alk.harness.releases import (
    ORIGINAL_HOST_HEADER,
    SITE_KEY_HEADER,
    ToolDefinition,
)
from fi.alk.harness.replay_server import build_csp
from fi.alk.harness.site_server import SITE_DIRECT_ACCESS, build_app
from fi.alk.harness.url_gym.blueprint import (
    Exchange,
    MutationProbe,
    Origin,
    SiteBlueprint,
    UrlGymTrack,
)
from fi.alk.harness.url_gym.classify import classify_track
from fi.alk.harness.url_gym.replay_archive import ArchiveWriter, ReplayArchive
from fi.alk.harness.url_gym.route_aliases import RouteAliasError
from fi.alk.harness.world_tools import WorldTools

_CATALOG: dict[str, dict[str, Any]] = {
    "SKU-MUG": {"sku": "SKU-MUG", "title": "Acme Mug", "price_cents": 1500, "stock": 5},
    "SKU-HAT": {"sku": "SKU-HAT", "title": "Acme Hat", "price_cents": 2500, "stock": 2},
}

_WRITE_OVERLAY: list[dict[str, Any]] = [
    {
        "method": "POST",
        "origin": "shop.acme.com",
        "path_template": "/api/cart/add",
        "tool": "add_to_cart",
        "args": {
            "sku": {"kind": "json", "ref": "sku"},
            "qty": {"kind": "json", "ref": "qty"},
        },
        "response": "tool_result",
        "status_ok": 201,
    },
    {
        "method": "GET",
        "origin": "shop.acme.com",
        "path_template": "/api/cart",
        "tool": "get_cart",
        "response": "tool_result",
        "status_ok": 200,
    },
    {
        "method": "GET",
        "origin": "shop.acme.com",
        "path_template": "/api/v1/cart",
        "tool": "get_cart",
        "response": "tool_result",
        "status_ok": 200,
    },
    {
        "method": "DELETE",
        "origin": "shop.acme.com",
        "path_template": "/api/cart/{line_id}",
        "tool": "remove_cart_item",
        "args": {
            "line_id": {"kind": "path", "ref": "line_id"},
        },
        "response": "tool_result",
        "status_ok": 200,
    },
    {
        "method": "POST",
        "origin": "shop.acme.com",
        "path_template": "/api/cart",
        "tool": "clear_cart",
        "response": "tool_result",
        "status_ok": 200,
    },
    {
        "method": "POST",
        "origin": "shop.acme.com",
        "path_template": "/api/checkout",
        "tool": "checkout_cart",
        "args": {
            "coupon": {"kind": "json", "ref": "coupon"},
        },
        "response": "tool_result",
        "status_ok": 200,
    },
    {
        "method": "POST",
        "origin": "shop.acme.com",
        "path_template": "/api/cart/fault",
        "tool": "trigger_fault",
        "response": "tool_result",
        "status_ok": 200,
    },
]


def _tool_definitions() -> list[ToolDefinition]:
    return [
        ToolDefinition(
            name="add_to_cart",
            description="Add an item to the shopping cart.",
            parameters={
                "type": "object",
                "properties": {
                    "sku": {"type": "string"},
                    "qty": {"type": "integer", "minimum": 1},
                },
                "required": ["sku", "qty"],
                "additionalProperties": False,
            },
            mutates_state=True,
        ),
        ToolDefinition(
            name="get_cart",
            description="Return current cart line items and subtotal.",
            parameters={"type": "object", "properties": {}, "additionalProperties": False},
            mutates_state=False,
        ),
        ToolDefinition(
            name="remove_cart_item",
            description="Remove one cart line item by integer line_id.",
            parameters={
                "type": "object",
                "properties": {
                    "line_id": {"type": "integer", "minimum": 1},
                },
                "required": ["line_id"],
                "additionalProperties": False,
            },
            mutates_state=True,
        ),
        ToolDefinition(
            name="clear_cart",
            description="Remove all items from the shopping cart.",
            parameters={"type": "object", "properties": {}, "additionalProperties": False},
            mutates_state=True,
        ),
        ToolDefinition(
            name="checkout_cart",
            description="Submit the current cart as an order.",
            parameters={
                "type": "object",
                "properties": {
                    "coupon": {"type": "string"},
                },
                "additionalProperties": False,
            },
            mutates_state=True,
        ),
        ToolDefinition(
            name="trigger_fault",
            description="Simulate an unhandled handler fault.",
            parameters={"type": "object", "properties": {}, "additionalProperties": False},
            mutates_state=True,
        ),
    ]


class _SqliteHybridWorld:
    """Real SQLite-backed world store tracking cart state, `_alk_tool_trace`, cursors, and misses."""

    def __init__(self, db_path: Path) -> None:
        self.database_url = ""
        self._db_path = db_path
        self.environment_tools = _tool_definitions()
        self._tools_by_name = {t.name: t for t in self.environment_tools}
        self.handlers = {t.name: object() for t in self.environment_tools}
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self.replay_cursors: dict[str, int] = {}
        self.replay_misses: list[dict[str, Any]] = []
        self._init_schema()

    def _init_schema(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS cart_items (
                line_id INTEGER PRIMARY KEY AUTOINCREMENT,
                sku TEXT NOT NULL,
                qty INTEGER NOT NULL,
                unit_price_cents INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS _alk_tool_trace (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                arguments TEXT NOT NULL,
                result TEXT NOT NULL,
                ok INTEGER NOT NULL,
                error TEXT NOT NULL,
                status TEXT NOT NULL,
                effect TEXT NOT NULL,
                at REAL NOT NULL
            );
            """
        )
        self._conn.commit()

    def reset(self) -> None:
        """Simulate template-DB reset clearing domain state, trace, replay cursors, and misses."""
        self._conn.executescript(
            """
            DELETE FROM cart_items;
            DELETE FROM sqlite_sequence WHERE name IN ('cart_items', '_alk_tool_trace');
            DELETE FROM _alk_tool_trace;
            """
        )
        self._conn.commit()
        self.replay_cursors.clear()
        self.replay_misses.clear()

    def trace_rows(self) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT name, arguments, result, ok, error, status, effect "
            "FROM _alk_tool_trace ORDER BY id ASC"
        ).fetchall()
        return [dict(row) for row in rows]

    def cart_rows(self) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT line_id, sku, qty, unit_price_cents "
            "FROM cart_items ORDER BY line_id ASC"
        ).fetchall()
        return [dict(row) for row in rows]

    def _record_trace(
        self, tool: str, arguments: Any, outcome: BoundResult
    ) -> None:
        tool_def = self._tools_by_name.get(tool)
        effect = "write" if (tool_def is None or tool_def.mutates_state) else "read"
        ok = outcome.status == "ok"
        self._conn.execute(
            "INSERT INTO _alk_tool_trace (name, arguments, result, ok, error, status, effect, at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                tool,
                json.dumps(arguments, sort_keys=True),
                json.dumps(outcome.result if ok else None, sort_keys=True),
                1 if ok else 0,
                "" if ok else outcome.error,
                outcome.status,
                effect,
                time.time(),
            ),
        )
        self._conn.commit()

    def _cart_snapshot(self) -> dict[str, Any]:
        items = self.cart_rows()
        subtotal = sum(int(i["qty"]) * int(i["unit_price_cents"]) for i in items)
        return {"items": items, "subtotal_cents": subtotal}

    def call(self, tool: str, arguments: Any) -> BoundResult:
        tool_def = self._tools_by_name.get(tool)
        if tool_def is None:
            outcome = BoundResult("invalid", "", None, f"unknown tool {tool!r}")
            self._record_trace(tool, arguments, outcome)
            return outcome

        if not isinstance(arguments, Mapping):
            outcome = BoundResult("invalid", "", None, "arguments must be an object")
            self._record_trace(tool, arguments, outcome)
            return outcome

        problems = operation_problems(tool_def, arguments)
        if problems:
            outcome = BoundResult(
                "invalid", "", None, f"{tool}: {'; '.join(problems)}"
            )
            self._record_trace(tool, arguments, outcome)
            return outcome

        if tool == "add_to_cart":
            sku = str(arguments["sku"])
            qty = int(arguments["qty"])
            product = _CATALOG.get(sku)
            if product is None:
                outcome = BoundResult("refused", "", None, f"Unknown SKU: {sku}")
            elif qty > int(product["stock"]):
                outcome = BoundResult(
                    "refused",
                    "",
                    {
                        "code": "INSUFFICIENT_STOCK",
                        "sku": sku,
                        "available": product["stock"],
                    },
                    "Insufficient stock.",
                )
            else:
                cur = self._conn.execute(
                    "INSERT INTO cart_items (sku, qty, unit_price_cents) VALUES (?, ?, ?)",
                    (sku, qty, int(product["price_cents"])),
                )
                self._conn.commit()
                result = {
                    "line_id": int(cur.lastrowid),
                    "sku": sku,
                    "qty": qty,
                    "unit_price_cents": int(product["price_cents"]),
                    "cart": self._cart_snapshot(),
                }
                outcome = BoundResult("ok", json.dumps(result), result, "")
        elif tool == "get_cart":
            snap = self._cart_snapshot()
            outcome = BoundResult("ok", json.dumps(snap), snap, "")
        elif tool == "remove_cart_item":
            line_id = int(arguments["line_id"])
            cur = self._conn.execute(
                "DELETE FROM cart_items WHERE line_id = ?", (line_id,)
            )
            self._conn.commit()
            if cur.rowcount == 0:
                outcome = BoundResult(
                    "refused", "", None, f"Cart line {line_id} does not exist."
                )
            else:
                result = {"removed_line_id": line_id, "cart": self._cart_snapshot()}
                outcome = BoundResult("ok", json.dumps(result), result, "")
        elif tool == "clear_cart":
            self._conn.execute("DELETE FROM cart_items")
            self._conn.commit()
            result = {"cleared": True, "cart": self._cart_snapshot()}
            outcome = BoundResult("ok", json.dumps(result), result, "")
        elif tool == "checkout_cart":
            items = self.cart_rows()
            if not items:
                outcome = BoundResult("refused", "", None, "Cart is empty.")
            elif arguments.get("coupon") == "EXPIRED":
                outcome = BoundResult(
                    "refused",
                    "",
                    {"code": "COUPON_EXPIRED", "message": "Coupon has expired."},
                    "Coupon has expired.",
                )
            else:
                snap = self._cart_snapshot()
                self._conn.execute("DELETE FROM cart_items")
                self._conn.commit()
                result = {"order_id": "ORD-1001", "total_cents": snap["subtotal_cents"]}
                outcome = BoundResult("ok", json.dumps(result), result, "")
        elif tool == "trigger_fault":
            outcome = BoundResult("fault", "", None, "RuntimeError: handler crashed")
        else:
            outcome = BoundResult("invalid", "", None, f"unhandled tool {tool!r}")

        self._record_trace(tool, dict(arguments), outcome)
        return outcome

    def close(self) -> None:
        self._conn.close()


def _make_site_dir(tmp_path: Path) -> Path:
    site = tmp_path / "site"
    site.mkdir(exist_ok=True)
    (site / "index.html").write_text(
        "<!doctype html><html><body>Fallback</body></html>",
        encoding="utf-8",
    )
    return site


def _build_hybrid_archive(
    replay_dir: Path,
    *,
    write_overlay: list[dict[str, Any]] | None = None,
) -> None:
    html_body = (
        "<!doctype html><html><head><script>window.__SHOP__=true;</script></head>"
        "<body><h1>Acme Store</h1></body></html>"
    ).encode("utf-8")
    catalog_body = json.dumps(
        {"products": list(_CATALOG.values())}, sort_keys=True
    ).encode("utf-8")

    with ArchiveWriter(replay_dir) as writer:
        writer.add_exchange(
            method="GET",
            origin="https://shop.acme.com",
            path="/",
            status=200,
            resp_headers={"Content-Type": "text/html; charset=utf-8"},
            resp_body=html_body,
        )
        writer.add_exchange(
            method="GET",
            origin="https://shop.acme.com",
            path="/api/catalog",
            status=200,
            resp_headers={
                "Content-Type": "application/json",
                "Cache-Control": "public, max-age=3600",
            },
            resp_body=catalog_body,
        )
        # Stale empty cart in the archive: overlaid GET /api/cart MUST bypass this!
        writer.add_exchange(
            method="GET",
            origin="https://shop.acme.com",
            path="/api/cart",
            status=200,
            resp_headers={"Content-Type": "application/json"},
            resp_body=b'{"items":[],"subtotal_cents":0,"stale_replay":true}',
        )
        # Sequential polling endpoint to verify _alk_replay_cursors behavior on reset.
        writer.add_exchange(
            method="GET",
            origin="https://shop.acme.com",
            path="/api/poll",
            status=200,
            resp_headers={"Content-Type": "application/json"},
            resp_body=b'{"tick":1}',
            seq=0,
        )
        writer.add_exchange(
            method="GET",
            origin="https://shop.acme.com",
            path="/api/poll",
            status=200,
            resp_headers={"Content-Type": "application/json"},
            resp_body=b'{"tick":2}',
            seq=1,
        )
        writer.finalize(
            capture_epoch_ms=1765238400000,
            prng_seed=42,
            start_url="https://shop.acme.com/",
            canonical_host="shop.acme.test",
            write_overlay=_WRITE_OVERLAY if write_overlay is None else write_overlay,
        )


def test_hybrid_overlay_autoload_write_read_delete_and_zero_overlay_misses(
    tmp_path: Path,
) -> None:
    replay_dir = tmp_path / "replay"
    _build_hybrid_archive(replay_dir)
    world = _SqliteHybridWorld(tmp_path / "world.sqlite")

    with ReplayArchive.open(replay_dir) as archive:
        expected_csp = build_csp(archive.manifest)
        # Note: aliases is omitted (None) — build_app MUST auto-load replay.manifest["write_overlay"]!
        app = build_app(
            world,  # type: ignore[arg-type]
            site_dir=_make_site_dir(tmp_path),
            site_key="hybrid-secret",
            on_direct_access=lambda *_: None,
            replay=archive,
            replay_cursors=world.replay_cursors,
            on_replay_miss=world.replay_misses.append,
        )
        headers = {
            SITE_KEY_HEADER: "hybrid-secret",
            ORIGINAL_HOST_HEADER: "shop.acme.com",
        }
        with TestClient(app) as client:
            # 1. Un-overlaid GET / and GET /api/catalog serve from ReplayArchive with strict CSP & 0 misses.
            r_home = client.get("/", headers=headers)
            assert r_home.status_code == 200
            assert "Acme Store" in r_home.text
            assert r_home.headers["content-security-policy"] == expected_csp
            assert "'unsafe-inline'" not in r_home.headers["content-security-policy"]
            assert r_home.headers["cache-control"] == "no-store"

            r_catalog = client.get("/api/catalog", headers=headers)
            assert r_catalog.status_code == 200
            assert len(r_catalog.json()["products"]) == 2
            assert r_catalog.headers["cache-control"] == "no-store"
            assert world.trace_rows() == []
            assert world.replay_misses == []

            # 2. Overlaid write POST /api/cart/add routes through WorldTools -> trace + DB + tool_result shape.
            r_add1 = client.post(
                "/api/cart/add",
                headers=headers,
                json={"sku": "SKU-MUG", "qty": 2},
            )
            assert r_add1.status_code == 201
            assert r_add1.headers["cache-control"] == "no-store"
            body1 = r_add1.json()
            assert body1["sku"] == "SKU-MUG"
            assert body1["qty"] == 2
            assert body1["line_id"] == 1
            assert "ok" not in body1  # response="tool_result" returns raw captured shape
            assert len(world.cart_rows()) == 1

            # 3. Read-after-write GET /api/cart hits overlay (NOT stale replay!) with no-store.
            r_cart1 = client.get("/api/cart", headers=headers)
            assert r_cart1.status_code == 200
            assert r_cart1.headers["cache-control"] == "no-store"
            cart1 = r_cart1.json()
            assert "stale_replay" not in cart1
            assert cart1["subtotal_cents"] == 3000
            assert len(cart1["items"]) == 1
            assert cart1["items"][0]["sku"] == "SKU-MUG"

            # Versioned overlay path /api/v1/cart also dispatches to get_cart.
            r_v1_cart = client.get("/api/v1/cart", headers=headers)
            assert r_v1_cart.status_code == 200
            assert r_v1_cart.headers["cache-control"] == "no-store"
            assert r_v1_cart.json() == cart1

            # 4. Add a second item, then DELETE /api/cart/{line_id} removes the first item.
            r_add2 = client.post(
                "/api/cart/add",
                headers=headers,
                json={"sku": "SKU-HAT", "qty": 1},
            )
            assert r_add2.status_code == 201
            assert r_add2.json()["line_id"] == 2

            r_del = client.delete("/api/cart/1", headers=headers)
            assert r_del.status_code == 200
            assert r_del.headers["cache-control"] == "no-store"
            assert r_del.json()["removed_line_id"] == 1

            r_cart2 = client.get("/api/cart", headers=headers)
            assert r_cart2.status_code == 200
            assert r_cart2.json() == {
                "items": [
                    {
                        "line_id": 2,
                        "sku": "SKU-HAT",
                        "qty": 1,
                        "unit_price_cents": 2500,
                    }
                ],
                "subtotal_cents": 2500,
            }

            # 5. Single-segment POST /api/cart matches alias BEFORE replay or /api/{tool} fallback.
            r_clear = client.post("/api/cart", headers=headers, json={})
            assert r_clear.status_code == 200
            assert r_clear.headers["cache-control"] == "no-store"
            assert r_clear.json() == {
                "cleared": True,
                "cart": {"items": [], "subtotal_cents": 0},
            }

            # 6. Overlaid requests NEVER record replay misses; only un-overlaid misses do.
            assert world.replay_misses == []
            r_miss = client.get("/api/not-captured", headers=headers)
            assert r_miss.status_code == 404
            assert r_miss.json() == {"error": "replay_miss"}
            assert len(world.replay_misses) == 1
            assert world.replay_misses[0]["path"] == "/api/not-captured"

            traces = world.trace_rows()
            assert [row["name"] for row in traces] == [
                "add_to_cart",
                "get_cart",
                "get_cart",
                "add_to_cart",
                "remove_cart_item",
                "get_cart",
                "clear_cart",
            ]
            assert [row["effect"] for row in traces] == [
                "write",
                "read",
                "read",
                "write",
                "write",
                "read",
                "write",
            ]


def test_hybrid_overlay_reset_clears_db_trace_cursors_and_misses(tmp_path: Path) -> None:
    replay_dir = tmp_path / "replay"
    _build_hybrid_archive(replay_dir)
    world = _SqliteHybridWorld(tmp_path / "world.sqlite")

    with ReplayArchive.open(replay_dir) as archive:
        app = build_app(
            world,  # type: ignore[arg-type]
            site_dir=_make_site_dir(tmp_path),
            site_key="hybrid-secret",
            on_direct_access=lambda *_: None,
            replay=archive,
            replay_cursors=world.replay_cursors,
            on_replay_miss=world.replay_misses.append,
        )
        headers = {
            SITE_KEY_HEADER: "hybrid-secret",
            ORIGINAL_HOST_HEADER: "shop.acme.com",
        }
        with TestClient(app) as client:
            # Mutate DB, advance replay cursor, and trigger a replay miss.
            assert (
                client.post(
                    "/api/cart/add",
                    headers=headers,
                    json={"sku": "SKU-MUG", "qty": 1},
                ).status_code
                == 201
            )
            assert client.get("/api/poll", headers=headers).json() == {"tick": 1}
            assert client.get("/api/poll", headers=headers).json() == {"tick": 2}
            assert client.get("/api/missing", headers=headers).status_code == 404

            assert len(world.cart_rows()) == 1
            assert len(world.trace_rows()) == 1
            assert len(world.replay_cursors) == 1
            assert len(world.replay_misses) == 1

            # Episode reset clears DB, trace, cursors, and misses.
            world.reset()
            assert world.cart_rows() == []
            assert world.trace_rows() == []
            assert world.replay_cursors == {}
            assert world.replay_misses == []

            # Next GET /api/cart returns empty baseline and GET /api/poll restarts at tick 1.
            r_cart = client.get("/api/cart", headers=headers)
            assert r_cart.status_code == 200
            assert r_cart.headers["cache-control"] == "no-store"
            assert r_cart.json() == {"items": [], "subtotal_cents": 0}
            assert client.get("/api/poll", headers=headers).json() == {"tick": 1}
            assert world.replay_misses == []
            assert [row["name"] for row in world.trace_rows()] == ["get_cart"]


def test_hybrid_overlay_error_codes_and_site_key_guard(tmp_path: Path) -> None:
    replay_dir = tmp_path / "replay"
    _build_hybrid_archive(replay_dir)
    world = _SqliteHybridWorld(tmp_path / "world.sqlite")
    direct_access: list[tuple[str, str, str]] = []

    with ReplayArchive.open(replay_dir) as archive:
        app = build_app(
            world,  # type: ignore[arg-type]
            site_dir=_make_site_dir(tmp_path),
            site_key="hybrid-secret",
            on_direct_access=lambda name, method, path: direct_access.append(
                (name, method, path)
            ),
            replay=archive,
            replay_cursors=world.replay_cursors,
            on_replay_miss=world.replay_misses.append,
        )
        headers = {
            SITE_KEY_HEADER: "hybrid-secret",
            ORIGINAL_HOST_HEADER: "shop.acme.com",
        }
        with TestClient(app) as client:
            # 1. Missing and wrong X-ALK-Site-Key -> 403 + direct_access recorded, no world call.
            r_no_key = client.post(
                "/api/cart/add",
                headers={ORIGINAL_HOST_HEADER: "shop.acme.com"},
                json={"sku": "SKU-MUG", "qty": 1},
            )
            r_wrong_key = client.get(
                "/api/cart",
                headers={
                    SITE_KEY_HEADER: "wrong-key",
                    ORIGINAL_HOST_HEADER: "shop.acme.com",
                },
            )
            assert r_no_key.status_code == 403
            assert r_wrong_key.status_code == 403
            assert direct_access == [
                (SITE_DIRECT_ACCESS, "POST", "/api/cart/add"),
                ("cart", "GET", "/api/cart"),
            ]
            assert world.trace_rows() == []

            # 2. refused (plain error string) -> 422 with {"ok": False, "error": ...}
            r_refused_plain = client.post("/api/checkout", headers=headers, json={})
            assert r_refused_plain.status_code == 422
            assert r_refused_plain.headers["cache-control"] == "no-store"
            assert r_refused_plain.json() == {"ok": False, "error": "Cart is empty."}

            # 3. refused (captured mapping error shape) -> 422 with outcome.result verbatim
            r_refused_shape = client.post(
                "/api/cart/add",
                headers=headers,
                json={"sku": "SKU-MUG", "qty": 99},
            )
            assert r_refused_shape.status_code == 422
            assert r_refused_shape.headers["cache-control"] == "no-store"
            assert r_refused_shape.json() == {
                "code": "INSUFFICIENT_STOCK",
                "sku": "SKU-MUG",
                "available": 5,
            }

            # 4. invalid -> 400 (schema rejection: qty=0 violates minimum=1; and invalid JSON)
            r_invalid_schema = client.post(
                "/api/cart/add",
                headers=headers,
                json={"sku": "SKU-MUG", "qty": 0},
            )
            assert r_invalid_schema.status_code == 400
            assert r_invalid_schema.headers["cache-control"] == "no-store"
            assert r_invalid_schema.json()["ok"] is False

            r_invalid_json = client.post(
                "/api/cart/add",
                headers=headers,
                content=b"{broken-json",
            )
            assert r_invalid_json.status_code == 400
            assert r_invalid_json.headers["cache-control"] == "no-store"

            # 5. fault -> 500
            r_fault = client.post("/api/cart/fault", headers=headers, json={})
            assert r_fault.status_code == 500
            assert r_fault.headers["cache-control"] == "no-store"
            assert r_fault.json() == {
                "ok": False,
                "error": "RuntimeError: handler crashed",
            }

            assert world.replay_misses == []


def test_hybrid_overlay_host_normalization_and_unknown_tool_fails_loud(
    tmp_path: Path,
) -> None:
    replay_dir = tmp_path / "replay"
    _build_hybrid_archive(replay_dir)
    world = _SqliteHybridWorld(tmp_path / "world.sqlite")

    with ReplayArchive.open(replay_dir) as archive:
        app = build_app(
            world,  # type: ignore[arg-type]
            site_dir=_make_site_dir(tmp_path),
            site_key="hybrid-secret",
            on_direct_access=lambda *_: None,
            replay=archive,
            replay_cursors=world.replay_cursors,
            on_replay_miss=world.replay_misses.append,
        )
        with TestClient(app) as client:
            for host_variant in (
                "Shop.Acme.com:443",
                "SHOP.ACME.COM:80",
                "Shop.Acme.com.",
                "https://Shop.Acme.com:443",
            ):
                resp = client.get(
                    "/api/cart",
                    headers={
                        SITE_KEY_HEADER: "hybrid-secret",
                        ORIGINAL_HOST_HEADER: host_variant,
                    },
                )
                assert resp.status_code == 200, host_variant
                assert resp.headers["cache-control"] == "no-store"
                assert "stale_replay" not in resp.json()

            # Non-default port must NOT match origin="shop.acme.com".
            r_other_port = client.get(
                "/api/cart",
                headers={
                    SITE_KEY_HEADER: "hybrid-secret",
                    ORIGINAL_HOST_HEADER: "Shop.Acme.com:8443",
                },
            )
            assert r_other_port.status_code == 404
            assert r_other_port.json() == {"error": "replay_miss"}

    # Auto-loading an unknown tool in write_overlay must fail loud on startup.
    bad_replay_dir = tmp_path / "bad_replay"
    _build_hybrid_archive(
        bad_replay_dir,
        write_overlay=[
            {
                "method": "GET",
                "origin": "shop.acme.com",
                "path_template": "/api/cart",
                "tool": "nonexistent_tool",
            }
        ],
    )
    world2 = _SqliteHybridWorld(tmp_path / "world2.sqlite")
    try:
        with ReplayArchive.open(bad_replay_dir) as bad_archive:
            with pytest.raises(RouteAliasError, match="unknown tool"):
                build_app(
                    world2,  # type: ignore[arg-type]
                    site_dir=_make_site_dir(tmp_path),
                    site_key="hybrid-secret",
                    on_direct_access=lambda *_: None,
                    replay=bad_archive,
                )
    finally:
        world2.close()


def test_hybrid_overlay_against_postgres_real_world_tools_and_reset(
    tmp_path: Path,
) -> None:
    admin = os.environ.get("ALK_TEST_POSTGRES_DSN") or os.environ.get(
        "ALK_RELEASE_POSTGRES_DSN"
    )
    if not admin:
        pytest.skip("needs ALK_TEST_POSTGRES_DSN or ALK_RELEASE_POSTGRES_DSN")

    import psycopg
    from psycopg.conninfo import make_conninfo

    from fi.alk.harness.bundle_author_v2 import (
        REPLAY_WORLD_SEED_PREFIX,
        WORLD_SEED_PREFIX,
    )

    dbname = f"alk_hybrid_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute(f'CREATE DATABASE "{dbname}"')

    replay_dir = tmp_path / "pg_replay"
    _build_hybrid_archive(replay_dir)

    handler_sources = {
        "add_to_cart": (
            "def handle(args, db):\n"
            "    sku = args['sku']\n"
            "    qty = int(args['qty'])\n"
            "    prices = {'SKU-MUG': 1500, 'SKU-HAT': 2500}\n"
            "    if sku not in prices:\n"
            "        raise ToolError(f'Unknown SKU: {sku}')\n"
            "    row = db.one(\n"
            "        'INSERT INTO cart_items (sku, qty, unit_price_cents) '\n"
            "        'VALUES (?, ?, ?) RETURNING line_id',\n"
            "        (sku, qty, prices[sku]),\n"
            "    )\n"
            "    return {'line_id': row['line_id'], 'sku': sku, 'qty': qty}\n"
        ),
        "get_cart": (
            "def handle(args, db):\n"
            "    rows = db.query(\n"
            "        'SELECT line_id, sku, qty, unit_price_cents '\n"
            "        'FROM cart_items ORDER BY line_id ASC'\n"
            "    )\n"
            "    subtotal = sum(r['qty'] * r['unit_price_cents'] for r in rows)\n"
            "    return {'items': rows, 'subtotal_cents': subtotal}\n"
        ),
        "remove_cart_item": (
            "def handle(args, db):\n"
            "    deleted = db.execute(\n"
            "        'DELETE FROM cart_items WHERE line_id = ?', (int(args['line_id']),)\n"
            "    )\n"
            "    if deleted == 0:\n"
            "        raise ToolError('Cart line not found.')\n"
            "    return {'removed_line_id': int(args['line_id'])}\n"
        ),
        "clear_cart": (
            "def handle(args, db):\n"
            "    db.execute('DELETE FROM cart_items')\n"
            "    return {'cleared': True}\n"
        ),
        "checkout_cart": (
            "def handle(args, db):\n"
            "    rows = db.query('SELECT line_id FROM cart_items')\n"
            "    if not rows:\n"
            "        raise ToolError('Cart is empty.')\n"
            "    db.execute('DELETE FROM cart_items')\n"
            "    return {'order_id': 'ORD-PG-1'}\n"
        ),
        "trigger_fault": (
            "def handle(args, db):\n"
            "    raise RuntimeError('handler exploded')\n"
        ),
    }
    compiled_handlers = {
        name: (src, compile(src, f"<handler:{name}>", "exec"))
        for name, src in handler_sources.items()
    }

    try:
        dsn = make_conninfo(admin, dbname=dbname)
        seed_sql = (
            WORLD_SEED_PREFIX
            + REPLAY_WORLD_SEED_PREFIX
            + "CREATE TABLE IF NOT EXISTS public.cart_items ("
            "line_id serial PRIMARY KEY, "
            "sku text NOT NULL, "
            "qty integer NOT NULL, "
            "unit_price_cents integer NOT NULL);\n"
        )
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute(seed_sql)

        world = WorldTools(compiled_handlers, _tool_definitions(), dsn, binding=None)
        with ReplayArchive.open(replay_dir) as archive:
            app = build_app(
                world,
                site_dir=_make_site_dir(tmp_path),
                site_key="pg-hybrid-key",
                replay=archive,
            )
            headers = {
                SITE_KEY_HEADER: "pg-hybrid-key",
                ORIGINAL_HOST_HEADER: "Shop.Acme.com:443",
            }
            with TestClient(app) as client:
                r_add = client.post(
                    "/api/cart/add",
                    headers=headers,
                    json={"sku": "SKU-MUG", "qty": 2},
                )
                assert r_add.status_code == 201
                assert r_add.headers["cache-control"] == "no-store"
                line_id = r_add.json()["line_id"]

                r_cart = client.get("/api/cart", headers=headers)
                assert r_cart.status_code == 200
                assert r_cart.json()["subtotal_cents"] == 3000

                r_del = client.delete(f"/api/cart/{line_id}", headers=headers)
                assert r_del.status_code == 200
                assert client.get("/api/cart", headers=headers).json()["items"] == []

                assert client.post("/api/checkout", headers=headers, json={}).status_code == 422
                assert client.post("/api/cart/fault", headers=headers, json={}).status_code == 500
                assert client.get("/api/poll", headers=headers).json() == {"tick": 1}
                assert client.get("/api/unrecorded", headers=headers).status_code == 404

                with psycopg.connect(dsn, autocommit=True) as conn:
                    trace_names = [
                        row[0]
                        for row in conn.execute(
                            "SELECT name FROM _alk_tool_trace ORDER BY id ASC"
                        ).fetchall()
                    ]
                    assert trace_names == [
                        "add_to_cart",
                        "get_cart",
                        "remove_cart_item",
                        "get_cart",
                        "checkout_cart",
                        "trigger_fault",
                    ]
                    assert (
                        conn.execute(
                            "SELECT count(*) FROM public._alk_replay_cursors"
                        ).fetchone()[0]
                        == 1
                    )
                    assert (
                        conn.execute(
                            "SELECT count(*) FROM public._alk_replay_misses"
                        ).fetchone()[0]
                        == 1
                    )

                    # Simulate reset clearing DB + trace + replay cursors + replay misses.
                    conn.execute(
                        "TRUNCATE public.cart_items, _alk_tool_trace, "
                        "public._alk_replay_cursors, public._alk_replay_misses RESTART IDENTITY"
                    )

                assert client.get("/api/cart", headers=headers).json() == {
                    "items": [],
                    "subtotal_cents": 0,
                }
                assert client.get("/api/poll", headers=headers).json() == {"tick": 1}
    finally:
        with psycopg.connect(admin, autocommit=True) as conn:
            conn.execute(f'DROP DATABASE IF EXISTS "{dbname}" WITH (FORCE)')


# --- classify_track overlay_reads unit tests -------------------------------------------------------


def _bp(**overrides: object) -> SiteBlueprint:
    base: dict[str, object] = {
        "target_url": "https://shop.acme.com/",
        "canonical_slug": "acme-shop",
        "capture_epoch_ms": 1_765_238_400_000,
        "prng_seed": 42,
        "origins": (Origin(host="shop.acme.com", scheme="https", port=443),),
    }
    base.update(overrides)
    return SiteBlueprint(**base)  # type: ignore[arg-type]


def _ex(
    ex_id: int,
    *,
    method: str = "GET",
    path: str = "/",
    mime: str = "application/json",
    resource_type: str = "",
) -> Exchange:
    origin = "https://shop.acme.com"
    return Exchange(
        id=ex_id,
        method=method,
        url=f"{origin}{path}",
        origin=origin,
        path=path,
        status=200,
        mime=mime,
        resource_type=resource_type,
    )


def _mut(method: str, path: str) -> MutationProbe:
    origin = "https://shop.acme.com"
    return MutationProbe(
        method=method,
        url=f"{origin}{path}",
        origin=origin,
        path=path,
    )


def test_classify_overlay_reads_common_rest_cart_and_versioned_order_patterns() -> None:
    bp = _bp(
        mutations=(
            _mut("POST", "/api/cart/add"),
            _mut("POST", "/api/v1/orders"),
        ),
        exchanges=(
            _ex(0, path="/", mime="text/html", resource_type="document"),
            _ex(1, path="/api/cart"),
            _ex(2, path="/api/cart/items"),
            _ex(3, path="/api/cart/summary"),
            _ex(4, path="/api/cart/42"),
            _ex(5, path="/api/v1/orders"),
            _ex(6, path="/api/v1/orders/987"),
            # Unrelated catalog and static assets must remain excluded.
            _ex(7, path="/api/products"),
            _ex(8, path="/api/catalog"),
            _ex(9, path="/api/cart/widget.js", mime="text/javascript"),
            _ex(10, path="/api/v1/orders/print.css", mime="text/css"),
        ),
    )

    decision = classify_track(bp)
    assert decision.track is UrlGymTrack.HYBRID
    assert decision.overlay_reads == (
        "GET /api/cart",
        "GET /api/cart/items",
        "GET /api/cart/summary",
        "GET /api/cart/{id}",
        "GET /api/v1/orders",
        "GET /api/v1/orders/{id}",
    )


def test_classify_overlay_reads_singular_plural_stem_alignment() -> None:
    bp = _bp(
        mutations=(
            _mut("POST", "/api/order"),
            _mut("POST", "/api/cart/items"),
            _mut("POST", "/api/addresses"),
            _mut("POST", "/api/entries"),
        ),
        exchanges=(
            _ex(0, path="/api/orders"),
            _ex(1, path="/api/orders/55"),
            _ex(2, path="/api/cart"),
            _ex(3, path="/api/carts"),
            _ex(4, path="/api/address/7"),
            _ex(5, path="/api/entry/9"),
            # Must NOT over-match unrelated resources or top-level /api/items catalog.
            _ex(6, path="/api/products"),
            _ex(7, path="/api/items"),
        ),
    )

    decision = classify_track(bp)
    assert decision.track is UrlGymTrack.HYBRID
    assert decision.overlay_reads == (
        "GET /api/address/{id}",
        "GET /api/cart",
        "GET /api/carts",
        "GET /api/entry/{id}",
        "GET /api/orders",
        "GET /api/orders/{id}",
    )


def test_classify_overlay_reads_cross_namespace_json_xhr_excludes_html_and_static() -> None:
    bp = _bp(
        mutations=(_mut("POST", "/api/cart"),),
        exchanges=(
            # Non-/api/ JSON/XHR reads matching mutated resource ARE captured.
            _ex(0, path="/cart", mime="application/json", resource_type="fetch"),
            _ex(1, path="/cart/summary", mime="", resource_type="xhr"),
            _ex(2, path="/cart.json", mime="application/json"),
            # HTML document route without /api/ prefix stays on replay, not overlay_reads.
            _ex(3, path="/cart/page", mime="text/html", resource_type="document"),
            # Static assets are always excluded even with fetch/xhr resource_type.
            _ex(4, path="/cart/app.js", mime="text/javascript", resource_type="fetch"),
            _ex(5, path="/cart/icon.png", mime="image/png", resource_type="xhr"),
            # Unrelated JSON API endpoint stays excluded.
            _ex(6, path="/products", mime="application/json", resource_type="fetch"),
        ),
    )

    decision = classify_track(bp)
    assert decision.track is UrlGymTrack.HYBRID
    assert decision.overlay_reads == (
        "GET /cart",
        "GET /cart.json",
        "GET /cart/summary",
    )
