"""Unit tests for URL-to-Gym API surface and entity inference."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from fi.alk.harness.url_gym.api_inference import (
    API_SURFACE_FILENAME,
    API_SURFACE_SCHEMA_VERSION,
    ENDPOINT_KINDS,
    ENTITIES_FILENAME,
    ENTITIES_SCHEMA_VERSION,
    infer_api_surface,
    infer_json_schema,
    label_graphql_endpoint_kind,
    label_rest_endpoint_kind,
    write_api_inference,
)
from fi.alk.harness.url_gym.blueprint import (
    Exchange,
    MutationProbe,
    OpenApiDigest,
    Origin,
    SiteBlueprint,
)


def _bp(**overrides: Any) -> SiteBlueprint:
    base: dict[str, Any] = {
        "target_url": "https://shop.acme.com/",
        "canonical_slug": "acme-shop",
        "capture_epoch_ms": 1_765_238_400_000,
        "prng_seed": 1337,
        "origins": (Origin(host="shop.acme.com", scheme="https", port=443),),
    }
    base.update(overrides)
    return SiteBlueprint(**base)


def _exchange(
    ex_id: int,
    *,
    method: str = "GET",
    origin: str = "https://shop.acme.com",
    path: str = "/api/orders",
    query: tuple[tuple[str, str], ...] = (),
    status: int = 200,
    mime: str = "application/json",
    resource_type: str = "fetch",
    req_body_ref: str | None = None,
    resp_body_ref: str | None = None,
) -> Exchange:
    qs = ""
    if query:
        qs = "?" + "&".join(f"{k}={v}" for k, v in query)
    return Exchange(
        id=ex_id,
        method=method,
        url=f"{origin}{path}{qs}",
        origin=origin,
        path=path,
        query=query,
        status=status,
        mime=mime,
        resource_type=resource_type,
        req_body_ref=req_body_ref,
        resp_body_ref=resp_body_ref,
    )


def _write_body_rel(root: Path, rel_path: str, payload: Any) -> str:
    target = root / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(payload), encoding="utf-8")
    return rel_path


def _write_body_sha256(root: Path, payload: Any) -> str:
    raw = json.dumps(payload, sort_keys=True).encode("utf-8")
    digest = hashlib.sha256(raw).hexdigest()
    target = root / "bodies" / digest[:2] / digest
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(raw)
    return f"sha256:{digest}"


# ---------------------------------------------------------------------------
# 1. REST path templating & clustering
# ---------------------------------------------------------------------------


def test_rest_templating_all_id_classes_and_param_naming() -> None:
    bp = _bp(
        exchanges=(
            # int IDs
            _exchange(0, path="/api/orders/101"),
            _exchange(1, path="/api/orders/102"),
            # uuid IDs
            _exchange(2, path="/api/sessions/550e8400-e29b-41d4-a716-446655440000"),
            _exchange(3, path="/api/sessions/660e8400-e29b-41d4-a716-446655440001"),
            # hex>=16 IDs (including all-alpha hex without digits)
            _exchange(4, path="/api/tokens/507f1f77bcf86cd799439011"),
            _exchange(5, path="/api/tokens/deadbeefcafebabe"),
            # slug-with-digits IDs
            _exchange(6, path="/api/products/ord-102"),
            _exchange(7, path="/api/products/item_42"),
            _exchange(8, path="/api/products/SKU-9"),
            # nested multi-param with singularized names
            _exchange(9, path="/api/users/10/items/1"),
            _exchange(10, path="/api/users/20/items/2"),
            # collision avoidance when the same preceding noun repeats
            _exchange(11, path="/api/nodes/1/nodes/2"),
            _exchange(12, path="/api/nodes/3/nodes/4"),
            # namespace-only prefix -> {id}, and consecutive params -> {param_N}
            _exchange(13, path="/api/v1/100/200"),
            _exchange(14, path="/api/v1/300/400"),
        )
    )

    result = infer_api_surface(bp)
    templates = {ep.path_template: ep for ep in result.endpoints}

    assert "/api/orders/{order_id}" in templates
    assert templates["/api/orders/{order_id}"].path_params == ("order_id",)
    assert templates["/api/orders/{order_id}"].observed_count == 2

    assert "/api/sessions/{session_id}" in templates
    assert templates["/api/sessions/{session_id}"].path_params == ("session_id",)

    assert "/api/tokens/{token_id}" in templates
    assert templates["/api/tokens/{token_id}"].path_params == ("token_id",)

    assert "/api/products/{product_id}" in templates
    assert templates["/api/products/{product_id}"].observed_count == 3

    assert "/api/users/{user_id}/items/{item_id}" in templates
    assert templates["/api/users/{user_id}/items/{item_id}"].path_params == (
        "user_id",
        "item_id",
    )

    assert "/api/nodes/{node_id}/nodes/{node_id_2}" in templates
    assert templates["/api/nodes/{node_id}/nodes/{node_id_2}"].path_params == (
        "node_id",
        "node_id_2",
    )

    assert "/api/v1/{id}/{param_2}" in templates
    assert templates["/api/v1/{id}/{param_2}"].path_params == ("id", "param_2")


def test_rest_templating_guards_single_example_literals_versions_and_origin_method() -> None:
    bp = _bp(
        exchanges=(
            # Single ID example (even repeated twice with same ID) must NOT template.
            _exchange(0, path="/api/orders/999"),
            _exchange(1, path="/api/orders/999"),
            # Literal non-ID segments must NOT template.
            _exchange(2, path="/api/reports/active"),
            _exchange(3, path="/api/reports/archived"),
            # API version segments v1/v2 must NOT template as slug-with-digits.
            _exchange(4, path="/api/v1/catalog"),
            _exchange(5, path="/api/v2/catalog"),
            # Literal sibling coexists cleanly alongside templated IDs.
            _exchange(6, path="/api/tickets/10"),
            _exchange(7, path="/api/tickets/20"),
            _exchange(8, path="/api/tickets/summary"),
            # Different origins must not cluster together.
            _exchange(9, origin="https://a.acme.com", path="/api/widgets/1"),
            _exchange(10, origin="https://b.acme.com", path="/api/widgets/2"),
            # Different methods must not cluster together.
            _exchange(11, method="GET", path="/api/jobs/1"),
            _exchange(12, method="DELETE", path="/api/jobs/2"),
        )
    )

    result = infer_api_surface(bp)
    by_key = {(ep.origin, ep.method, ep.path_template) for ep in result.endpoints}

    assert ("https://shop.acme.com", "GET", "/api/orders/999") in by_key
    assert ("https://shop.acme.com", "GET", "/api/reports/active") in by_key
    assert ("https://shop.acme.com", "GET", "/api/reports/archived") in by_key
    assert ("https://shop.acme.com", "GET", "/api/v1/catalog") in by_key
    assert ("https://shop.acme.com", "GET", "/api/v2/catalog") in by_key
    assert ("https://shop.acme.com", "GET", "/api/tickets/{ticket_id}") in by_key
    assert ("https://shop.acme.com", "GET", "/api/tickets/summary") in by_key
    assert ("https://a.acme.com", "GET", "/api/widgets/1") in by_key
    assert ("https://b.acme.com", "GET", "/api/widgets/2") in by_key
    assert ("https://shop.acme.com", "GET", "/api/jobs/1") in by_key
    assert ("https://shop.acme.com", "DELETE", "/api/jobs/2") in by_key


def test_ignores_static_assets_telemetry_ad_trackers_and_html_pages() -> None:
    bp = _bp(
        exchanges=(
            _exchange(0, path="/", mime="text/html", resource_type="document"),
            _exchange(1, path="/static/app.js", mime="application/javascript", resource_type="script"),
            _exchange(2, path="/assets/logo.png", mime="image/png", resource_type="image"),
            _exchange(3, origin="https://www.google-analytics.com", method="POST", path="/g/collect"),
            _exchange(4, origin="https://ingest.sentry.io", method="POST", path="/api/1/envelope"),
            _exchange(5, origin="https://doubleclick.net", method="GET", path="/pixel"),
            _exchange(6, path="/telemetry/events", method="POST"),
            _exchange(7, path="/api/orders", method="OPTIONS"),
            _exchange(8, path="/api/orders", method="GET", mime="application/json"),
        )
    )

    result = infer_api_surface(bp)
    assert len(result.endpoints) == 1
    assert result.endpoints[0].path_template == "/api/orders"
    assert result.endpoints[0].method == "GET"


# ---------------------------------------------------------------------------
# 2. GraphQL clustering & APQ resolution
# ---------------------------------------------------------------------------


def test_graphql_clustering_operation_extraction_and_apq_resolution() -> None:
    apq_hash = "a" * 64
    bodies: dict[str, Any] = {
        # Request 1: APQ hash-only BEFORE registration -> server replies PersistedQueryNotFound
        "gql_apq_miss_req": {
            "variables": {"status": "open"},
            "extensions": {"persistedQuery": {"version": 1, "sha256Hash": apq_hash}},
        },
        "gql_apq_miss_resp": {
            "errors": [{"message": "PersistedQueryNotFound", "extensions": {"code": "PERSISTED_QUERY_NOT_FOUND"}}]
        },
        # Request 2: APQ registration carrying both sha256Hash and query (operationName omitted!)
        "gql_apq_reg_req": {
            "query": "# fetch orders\nquery ListOrders($status: String) { orders(status: $status) { id status total } }",
            "variables": {"status": "open"},
            "extensions": {"persistedQuery": {"version": 1, "sha256Hash": apq_hash}},
        },
        "gql_apq_reg_resp": {
            "data": {"orders": [{"id": 1, "status": "open", "total": 45}]}
        },
        # Request 3: Subsequent APQ hash-only request AFTER registration
        "gql_apq_hit_req": {
            "variables": {"status": "paid"},
            "extensions": {"persistedQuery": {"version": 1, "sha256Hash": apq_hash}},
        },
        "gql_apq_hit_resp": {
            "data": {"orders": [{"id": 2, "status": "paid", "total": 90}]}
        },
        # Mutation without explicit operationName (extracted from query header)
        "gql_mut_req": {
            "query": "mutation ApproveOrder($id: ID!) { approveOrder(id: $id) { id status } }",
            "variables": {"id": "1"},
        },
        "gql_mut_resp": {
            "data": {"approveOrder": {"id": 1, "status": "approved"}}
        },
        # Non-/graphql REST search with {"query": "red shoes"} must stay REST, NOT GraphQL
        "rest_search_req": {"query": "red shoes"},
        "rest_search_resp": {"items": [{"id": 10, "name": "Red Running Shoe"}]},
    }

    bp = _bp(
        exchanges=(
            _exchange(
                0,
                method="POST",
                path="/graphql",
                req_body_ref="gql_apq_miss_req",
                resp_body_ref="gql_apq_miss_resp",
            ),
            _exchange(
                1,
                method="POST",
                path="/graphql",
                req_body_ref="gql_apq_reg_req",
                resp_body_ref="gql_apq_reg_resp",
            ),
            _exchange(
                2,
                method="POST",
                path="/graphql",
                req_body_ref="gql_apq_hit_req",
                resp_body_ref="gql_apq_hit_resp",
            ),
            _exchange(
                3,
                method="POST",
                path="/api/gql",
                req_body_ref="gql_mut_req",
                resp_body_ref="gql_mut_resp",
            ),
            _exchange(
                4,
                method="POST",
                path="/api/products/search",
                req_body_ref="rest_search_req",
                resp_body_ref="rest_search_resp",
            ),
        )
    )

    result = infer_api_surface(bp, bodies=bodies)
    gql_eps = {ep.operation_name: ep for ep in result.endpoints if ep.protocol == "graphql"}
    rest_eps = {ep.path_template: ep for ep in result.endpoints if ep.protocol == "rest"}

    assert set(gql_eps.keys()) == {"ListOrders", "ApproveOrder"}
    list_ep = gql_eps["ListOrders"]
    assert list_ep.observed_count == 3
    assert list_ep.graphql_operation_type == "query"
    assert list_ep.kind == "list"
    assert list_ep.apq_hashes == (apq_hash,)
    assert list_ep.request_schema is not None
    assert list_ep.request_schema["properties"]["status"]["type"] == "string"
    # PersistedQueryNotFound error response must NOT leak into response_schema.
    assert list_ep.response_schema is not None
    assert "errors" not in list_ep.response_schema.get("properties", {})
    assert "data" in list_ep.response_schema.get("properties", {})

    approve_ep = gql_eps["ApproveOrder"]
    assert approve_ep.graphql_operation_type == "mutation"
    assert approve_ep.kind == "action"

    # REST search endpoint remained REST and was labeled "search".
    assert "/api/products/search" in rest_eps
    assert rest_eps["/api/products/search"].kind == "search"

    # Entities extracted from GraphQL {"data": {"orders": [...]}}.
    entities_by_name = {e.name: e for e in result.entities}
    assert "order" in entities_by_name
    assert entities_by_name["order"].example_count == 2


def test_graphql_over_get_apq_and_all_kinds() -> None:
    assert label_graphql_endpoint_kind("mutation", "CreateOrder") == "create"
    assert label_graphql_endpoint_kind("mutation", "UpdateProfile") == "update"
    assert label_graphql_endpoint_kind("mutation", "DeleteItem") == "delete"
    assert label_graphql_endpoint_kind("mutation", "CancelSubscription") == "action"
    assert label_graphql_endpoint_kind("query", "SearchProducts") == "search"
    assert label_graphql_endpoint_kind("query", "ListInvoices") == "list"
    assert (
        label_graphql_endpoint_kind(
            "query", "OrderDetail", response_bodies=[{"data": {"order": {"id": 1}}}]
        )
        == "get"
    )
    assert (
        label_graphql_endpoint_kind(
            "query", "OrdersFeed", response_bodies=[{"data": {"orders": [{"id": 1}]}}]
        )
        == "list"
    )

    h = "b" * 64
    bp = _bp(
        exchanges=(
            _exchange(
                0,
                method="GET",
                path="/graphql",
                query=(
                    ("operationName", "GetUser"),
                    ("variables", json.dumps({"id": "7"})),
                    ("extensions", json.dumps({"persistedQuery": {"version": 1, "sha256Hash": h}})),
                ),
                resp_body_ref=json.dumps({"data": {"user": {"id": 7, "name": "Ada"}}}),
            ),
        )
    )
    result = infer_api_surface(bp)
    assert len(result.endpoints) == 1
    ep = result.endpoints[0]
    assert ep.protocol == "graphql"
    assert ep.operation_name == "GetUser"
    assert ep.kind == "get"
    assert ep.apq_hashes == (h,)


# ---------------------------------------------------------------------------
# 3. JSON Schema inference
# ---------------------------------------------------------------------------


def test_json_schema_union_bool_vs_int_required_enum_and_depth_guard() -> None:
    # Union of types, bool vs int, required keys, nested objects & array items
    examples = [
        {
            "id": 1,
            "active": True,
            "score": 10,
            "discount": None,
            "status": "pending",
            "tags": ["fast"],
            "meta": {"region": "us"},
        },
        {
            "id": 2,
            "active": False,
            "score": 10.5,
            "discount": 5,
            "status": "paid",
            "tags": ["fast", "vip"],
            "meta": {"region": "eu", "priority": 1},
            "optional_note": "rush",
        },
        {
            "id": 3,
            "active": 1,  # bool + int union -> ["boolean", "integer"]
            "score": 20,
            "discount": 15,
            "status": "pending",
            "tags": [],
            "meta": {"region": "us"},
        },
    ]

    schema = infer_json_schema(examples)
    assert schema["type"] == "object"
    assert schema["required"] == [
        "active",
        "discount",
        "id",
        "meta",
        "score",
        "status",
        "tags",
    ]
    assert "optional_note" not in schema["required"]

    props = schema["properties"]
    assert props["id"] == {"type": "integer"}
    assert props["active"] == {"type": ["boolean", "integer"]}
    assert props["score"] == {"type": "number"}
    assert props["discount"] == {"type": ["integer", "null"]}
    # 3 string examples with 2 distinct values -> sorted enum inferred
    assert props["status"] == {"type": "string", "enum": ["paid", "pending"]}
    # Array items schema
    assert props["tags"]["type"] == "array"
    assert props["tags"]["items"] == {"type": "string", "enum": ["fast", "vip"]}
    # Nested object required vs optional
    assert props["meta"]["required"] == ["region"]
    assert props["meta"]["properties"]["region"] == {
        "type": "string",
        "enum": ["eu", "us"],
    }

    # Enum boundaries: < 3 examples -> NO enum
    two_str = infer_json_schema(["a", "b"])
    assert two_str == {"type": "string"}
    assert "enum" not in two_str

    # Enum boundaries: exactly 12 distinct values across 12 examples -> enum emitted
    twelve_vals = [f"v{i:02d}" for i in range(12)]
    twelve_schema = infer_json_schema(twelve_vals)
    assert twelve_schema["enum"] == twelve_vals

    # Enum boundaries: 13 distinct values -> NO enum
    thirteen_vals = [f"v{i:02d}" for i in range(13)]
    thirteen_schema = infer_json_schema(thirteen_vals)
    assert "enum" not in thirteen_schema

    # Depth guard prevents RecursionError on deeply nested structures
    deep: dict[str, Any] = {"leaf": 1}
    for _ in range(40):
        deep = {"child": deep}
    bounded = infer_json_schema([deep], max_depth=4)
    cursor = bounded
    for _ in range(4):
        cursor = cursor["properties"]["child"]
    assert cursor == {"type": "object"}


# ---------------------------------------------------------------------------
# 4. Deterministic endpoint kind labeling (all 7 kinds)
# ---------------------------------------------------------------------------


def test_deterministic_rest_endpoint_kinds_cover_all_seven() -> None:
    labeled = {
        "list_arr": label_rest_endpoint_kind(
            "GET", "/api/orders", response_bodies=[[{"id": 1}, {"id": 2}]]
        ),
        "list_paginated": label_rest_endpoint_kind(
            "GET",
            "/api/catalog",
            response_bodies=[{"items": [{"id": 1}], "total": 10}],
        ),
        "get_param": label_rest_endpoint_kind(
            "GET", "/api/orders/{order_id}", response_bodies=[{"id": 1}]
        ),
        "get_singleton": label_rest_endpoint_kind(
            "GET", "/api/profile", response_bodies=[{"id": 1, "name": "Ada"}]
        ),
        "create": label_rest_endpoint_kind("POST", "/api/orders"),
        "update_put": label_rest_endpoint_kind("PUT", "/api/orders/{order_id}"),
        "update_patch": label_rest_endpoint_kind("PATCH", "/api/orders/{order_id}"),
        "delete": label_rest_endpoint_kind("DELETE", "/api/orders/{order_id}"),
        "action_approve": label_rest_endpoint_kind(
            "POST", "/api/orders/{order_id}/approve"
        ),
        "action_cancel": label_rest_endpoint_kind(
            "POST", "/api/orders/{order_id}/cancel"
        ),
        "action_checkout": label_rest_endpoint_kind("POST", "/api/checkout"),
        "search_query": label_rest_endpoint_kind(
            "GET",
            "/api/products",
            query_params=("q", "page"),
            response_bodies=[{"results": [{"id": 1}]}],
        ),
        "search_filter": label_rest_endpoint_kind(
            "GET", "/api/orders", query_params=("filter",)
        ),
        "search_post": label_rest_endpoint_kind("POST", "/api/products/search"),
    }

    assert labeled["list_arr"] == "list"
    assert labeled["list_paginated"] == "list"
    assert labeled["get_param"] == "get"
    assert labeled["get_singleton"] == "get"
    assert labeled["create"] == "create"
    assert labeled["update_put"] == "update"
    assert labeled["update_patch"] == "update"
    assert labeled["delete"] == "delete"
    assert labeled["action_approve"] == "action"
    assert labeled["action_cancel"] == "action"
    assert labeled["action_checkout"] == "action"
    assert labeled["search_query"] == "search"
    assert labeled["search_filter"] == "search"
    assert labeled["search_post"] == "search"
    assert set(labeled.values()) == set(ENDPOINT_KINDS)


# ---------------------------------------------------------------------------
# 5. Entity & FK inference + 400/422 validation constraints
# ---------------------------------------------------------------------------


def test_entity_fk_nested_refs_and_validation_constraints(tmp_path: Path) -> None:
    bp_root = tmp_path / "blueprint"
    users_ref = _write_body_sha256(
        bp_root,
        [
            {"id": 1, "email": "ada@example.test", "role": "admin"},
            {"id": 2, "email": "bob@example.test", "role": "buyer"},
        ],
    )
    orders_ref = _write_body_rel(
        bp_root,
        "bodies/orders.json",
        {
            "items": [
                {
                    "id": 100,
                    "user_id": 1,
                    "external_ref_id": "ext-99",
                    "customer": {"id": 50, "tier": "gold"},
                    "status": "open",
                },
                {
                    "id": 101,
                    "user_id": 2,
                    "external_ref_id": "ext-100",
                    "customer": {"id": 51, "tier": "silver"},
                    "status": "paid",
                },
            ],
            "total": 2,
        },
    )
    invoice_ref = _write_body_rel(
        bp_root,
        "bodies/invoice_1.json",
        {"invoice_id": "INV-1", "order_id": 100, "amount_cents": 2500},
    )
    err_400_ref = _write_body_rel(
        bp_root,
        "bodies/user_400.json",
        {"errors": {"email": ["invalid email address"]}},
    )
    err_422_ref = _write_body_rel(
        bp_root,
        "bodies/order_422.json",
        {"detail": [{"loc": ["body", "qty"], "msg": "must be >= 1", "type": "value_error.number.not_ge"}]},
    )

    bp = _bp(
        exchanges=(
            _exchange(0, path="/api/users", resp_body_ref=users_ref),
            _exchange(1, path="/api/orders", resp_body_ref=orders_ref),
            _exchange(2, path="/api/invoices/INV-1", resp_body_ref=invoice_ref),
            _exchange(3, method="POST", path="/api/users", status=400, resp_body_ref=err_400_ref),
        ),
        mutations=(
            MutationProbe(
                method="POST",
                url="https://shop.acme.com/api/orders",
                origin="https://shop.acme.com",
                path="/api/orders",
                content_type="application/json",
                response_observed=True,
                status=422,
                resp_body_ref=err_422_ref,
            ),
        ),
    )

    result = infer_api_surface(bp, blueprint_root=bp_root)
    entities = {e.name: e for e in result.entities}

    assert {"user", "order", "customer", "invoice"}.issubset(entities.keys())

    # Invoice uses <entity>_id primary key and has FK to order.id (no self-FK).
    invoice = entities["invoice"]
    assert invoice.primary_key == "invoice_id"
    assert [(fk.column, fk.target_entity, fk.target_column, fk.inference_source) for fk in invoice.foreign_keys] == [
        ("order_id", "order", "id", "suffix_id")
    ]

    # Order has suffix_id FK to user.id AND nested_object FK to customer.id,
    # while unknown external_ref_id does NOT fabricate a bogus FK.
    order = entities["order"]
    order_fks = {
        (fk.column, fk.target_entity, fk.target_column, fk.inference_source)
        for fk in order.foreign_keys
    }
    assert ("user_id", "user", "id", "suffix_id") in order_fks
    assert ("customer", "customer", "id", "nested_object") in order_fks
    assert all(fk.column != "external_ref_id" for fk in order.foreign_keys)

    # Validation constraints from 422 MutationProbe attached to order.
    assert len(order.constraints) == 1
    assert order.constraints[0].column == "qty"
    assert order.constraints[0].message == "must be >= 1"
    assert order.constraints[0].status == 422
    assert order.constraints[0].rule == "min"
    assert order.constraints[0].source_endpoint == "POST /api/orders"

    # Validation constraints from 400 Exchange attached to user.
    user = entities["user"]
    assert len(user.constraints) == 1
    assert user.constraints[0].column == "email"
    assert user.constraints[0].message == "invalid email address"
    assert user.constraints[0].status == 400
    assert user.constraints[0].rule == "format"


# ---------------------------------------------------------------------------
# 6. OpenAPI precedence (Mapping, JSON string, YAML string, OpenApiDigest)
# ---------------------------------------------------------------------------


def test_openapi_precedence_attaches_examples_and_supplements_unmapped() -> None:
    openapi_spec: dict[str, Any] = {
        "openapi": "3.0.3",
        "info": {"title": "Shop API", "version": "1.0.0"},
        "servers": [{"url": "https://shop.acme.com"}],
        "components": {
            "schemas": {
                "Order": {
                    "type": "object",
                    "required": ["id", "total_cents"],
                    "properties": {
                        "id": {"type": "integer"},
                        "total_cents": {"type": "integer"},
                        "coupon_code": {"type": "string"},
                    },
                }
            }
        },
        "paths": {
            "/api/orders/{orderId}": {
                "get": {
                    "operationId": "getOrderById",
                    "responses": {
                        "200": {
                            "description": "OK",
                            "content": {
                                "application/json": {
                                    "schema": {"$ref": "#/components/schemas/Order"}
                                }
                            },
                        }
                    },
                }
            },
            "/api/orders/{orderId}/refund": {
                "post": {
                    "operationId": "refundOrder",
                    "responses": {"200": {"description": "Refunded"}},
                }
            },
        },
    }

    bodies = {
        "ord_1": {"id": 101, "total_cents": 1500},
        "ord_2": {"id": 102, "total_cents": 2500},
        "cart": {"items": [{"id": 1, "sku": "SKU-1"}]},
    }
    bp = _bp(
        exchanges=(
            _exchange(0, path="/api/orders/101", resp_body_ref="ord_1"),
            _exchange(1, path="/api/orders/102", resp_body_ref="ord_2"),
            # Unmapped endpoint must still be supplemented via inference.
            _exchange(2, path="/api/cart", resp_body_ref="cart"),
        )
    )

    result = infer_api_surface(bp, openapi=openapi_spec, bodies=bodies)
    assert result.openapi_applied is True

    by_template = {(ep.method, ep.path_template): ep for ep in result.endpoints}

    # OpenAPI path parameter name {orderId} and resolved $ref schema win.
    get_order = by_template[("GET", "/api/orders/{orderId}")]
    assert get_order.schema_source == "openapi"
    assert get_order.openapi_operation_id == "getOrderById"
    assert get_order.path_params == ("orderId",)
    assert get_order.response_schema is not None
    assert "coupon_code" in get_order.response_schema["properties"]
    # Captured exchanges attached as concrete examples.
    assert get_order.observed_count == 2
    assert len(get_order.examples) == 2
    assert [ex.path for ex in get_order.examples] == [
        "/api/orders/101",
        "/api/orders/102",
    ]
    assert get_order.examples[0].response_body == {"id": 101, "total_cents": 1500}

    # Unobserved OpenAPI operation is still emitted.
    refund = by_template[("POST", "/api/orders/{orderId}/refund")]
    assert refund.schema_source == "openapi"
    assert refund.kind == "action"
    assert refund.observed_count == 0
    assert refund.examples == ()

    # Unmapped captured endpoint supplements the surface.
    cart = by_template[("GET", "/api/cart")]
    assert cart.schema_source == "inferred"
    assert cart.observed_count == 1


def test_openapi_raw_json_yaml_and_blueprint_digest() -> None:
    raw_json = json.dumps(
        {
            "openapi": "3.0.0",
            "paths": {
                "/api/items/{itemId}": {
                    "get": {
                        "operationId": "getItem",
                        "responses": {
                            "200": {
                                "content": {
                                    "application/json": {
                                        "schema": {
                                            "type": "object",
                                            "properties": {"id": {"type": "string"}},
                                        }
                                    }
                                }
                            }
                        },
                    }
                }
            },
        }
    )
    bp = _bp(exchanges=(_exchange(0, path="/api/items/abc-1"),))

    res_json = infer_api_surface(bp, openapi=raw_json)
    assert res_json.openapi_applied is True
    assert res_json.endpoints[0].path_template == "/api/items/{itemId}"
    assert res_json.endpoints[0].schema_source == "openapi"

    # Blueprint OpenApiDigest fallback when openapi arg is None.
    bp_with_digest = _bp(
        exchanges=(_exchange(0, path="/api/cart"),),
        openapi=OpenApiDigest(
            title="Shop API",
            version="1.0.0",
            servers=("https://shop.acme.com",),
            operations=(
                {
                    "method": "GET",
                    "path": "/api/cart",
                    "operationId": "getCart",
                    "response_schema": {"type": "object", "properties": {"total": {"type": "integer"}}},
                },
            ),
        ),
    )
    res_digest = infer_api_surface(bp_with_digest)
    assert res_digest.openapi_applied is True
    assert res_digest.endpoints[0].openapi_operation_id == "getCart"
    assert res_digest.endpoints[0].schema_source == "openapi"

    # YAML string parsing when PyYAML is installed.
    try:
        import yaml  # noqa: F401
    except ImportError:
        pytest.skip("PyYAML not installed")
    raw_yaml = """
openapi: 3.0.3
paths:
  /api/items/{itemId}:
    get:
      operationId: getItemYaml
      responses:
        "200":
          content:
            application/json:
              schema:
                type: object
                properties:
                  id:
                    type: string
"""
    res_yaml = infer_api_surface(bp, openapi=raw_yaml)
    assert res_yaml.openapi_applied is True
    assert res_yaml.endpoints[0].openapi_operation_id == "getItemYaml"


# ---------------------------------------------------------------------------
# 7. Atomic writer, determinism & symlink / path-traversal safety
# ---------------------------------------------------------------------------


def test_write_api_inference_atomic_and_deterministic(tmp_path: Path) -> None:
    bp = _bp(
        exchanges=(
            _exchange(
                0,
                path="/api/orders/101",
                resp_body_ref=json.dumps({"id": 101, "status": "open"}),
            ),
            _exchange(
                1,
                path="/api/orders/102",
                resp_body_ref=json.dumps({"id": 102, "status": "paid"}),
            ),
        )
    )
    res1 = infer_api_surface(bp)
    res2 = infer_api_surface(bp)

    out1 = tmp_path / "run1"
    out2 = tmp_path / "run2"
    api_p1, ent_p1 = write_api_inference(res1, out1)
    api_p2, ent_p2 = write_api_inference(res2, out2)

    assert api_p1.name == API_SURFACE_FILENAME
    assert ent_p1.name == ENTITIES_FILENAME
    assert api_p1.read_bytes() == api_p2.read_bytes()
    assert ent_p1.read_bytes() == ent_p2.read_bytes()

    api_doc = json.loads(api_p1.read_text(encoding="utf-8"))
    ent_doc = json.loads(ent_p1.read_text(encoding="utf-8"))
    assert api_doc["schema_version"] == API_SURFACE_SCHEMA_VERSION
    assert ent_doc["schema_version"] == ENTITIES_SCHEMA_VERSION
    assert api_doc["endpoints"][0]["path_template"] == "/api/orders/{order_id}"
    assert ent_doc["entities"][0]["name"] == "order"


def test_write_api_inference_refuses_symlinks(tmp_path: Path) -> None:
    res = infer_api_surface(_bp())

    # Symlink output directory refused
    real_dir = tmp_path / "real_out"
    real_dir.mkdir()
    link_dir = tmp_path / "link_out"
    link_dir.symlink_to(real_dir, target_is_directory=True)
    with pytest.raises(ValueError, match="symlink_refused"):
        write_api_inference(res, link_dir)

    # Symlink target file (api-surface.json) refused
    victim = tmp_path / "victim.json"
    victim.write_text("do-not-overwrite", encoding="utf-8")
    out_dir = tmp_path / "out_file_link"
    out_dir.mkdir()
    (out_dir / API_SURFACE_FILENAME).symlink_to(victim)
    with pytest.raises(ValueError, match="symlink_refused"):
        write_api_inference(res, out_dir)
    assert victim.read_text(encoding="utf-8") == "do-not-overwrite"

    # Symlink target file (entities.json) refused
    out_dir2 = tmp_path / "out_ent_link"
    out_dir2.mkdir()
    (out_dir2 / ENTITIES_FILENAME).symlink_to(victim)
    with pytest.raises(ValueError, match="symlink_refused"):
        write_api_inference(res, out_dir2)
    assert victim.read_text(encoding="utf-8") == "do-not-overwrite"


def test_body_loader_refuses_symlinks_and_path_traversal(tmp_path: Path) -> None:
    secret_file = tmp_path / "secret.json"
    secret_file.write_text(json.dumps({"id": 1, "secret": "leak"}), encoding="utf-8")

    bp_root = tmp_path / "bp"
    bodies_dir = bp_root / "bodies"
    bodies_dir.mkdir(parents=True)

    # Direct file symlink inside blueprint_root
    (bodies_dir / "sym.json").symlink_to(secret_file)
    # Symlinked subdirectory inside blueprint_root
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    (outside_dir / "nested.json").write_text(json.dumps({"id": 2, "secret": "leak2"}), encoding="utf-8")
    (bodies_dir / "escape_dir").symlink_to(outside_dir, target_is_directory=True)

    bp = _bp(
        exchanges=(
            _exchange(0, path="/api/a", resp_body_ref="bodies/sym.json"),
            _exchange(1, path="/api/b", resp_body_ref="bodies/escape_dir/nested.json"),
            _exchange(2, path="/api/c", resp_body_ref="../secret.json"),
            _exchange(3, path="/api/d", resp_body_ref=str(secret_file)),
        )
    )
    result = infer_api_surface(bp, blueprint_root=bp_root)
    assert all(ep.response_schema is None for ep in result.endpoints)
    assert result.entities == ()
