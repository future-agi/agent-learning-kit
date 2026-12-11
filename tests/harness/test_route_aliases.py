"""Unit tests for ``fi.alk.harness.url_gym.route_aliases``."""

from __future__ import annotations

import pytest

from fi.alk.harness.url_gym.route_aliases import (
    ArgSource,
    RouteAlias,
    RouteAliasError,
    extract_args,
    match,
    parse_route_aliases,
    validate_route_alias,
)


def test_literal_vs_parameterized_vs_wildcard_priority() -> None:
    table = parse_route_aliases(
        [
            {
                "method": "GET",
                "origin": None,
                "path_template": "/api/*",
                "tool": "fallback_api",
            },
            {
                "method": "GET",
                "origin": None,
                "path_template": "/api/orders/{id}",
                "tool": "get_order",
                "args": {"order_id": {"kind": "path", "ref": "id"}},
            },
            {
                "method": "GET",
                "origin": None,
                "path_template": "/api/orders/recent",
                "tool": "list_recent_orders",
            },
            {
                "method": "GET",
                "origin": None,
                "path_template": "/api/{resource}/recent",
                "tool": "list_recent_generic",
                "args": {"resource": {"kind": "path", "ref": "resource"}},
            },
        ]
    )

    # Literal beats parameterized
    res_literal = match(table, "GET", "shop.acme.com", "/api/orders/recent")
    assert res_literal is not None
    assert res_literal[0].tool == "list_recent_orders"
    assert res_literal[1] == {}

    # Parameterized beats wildcard
    res_param = match(table, "GET", "shop.acme.com", "/api/orders/42")
    assert res_param is not None
    assert res_param[0].tool == "get_order"
    assert res_param[1] == {"id": "42"}

    # Earlier literal (/api/orders/{id}) beats earlier param (/api/{resource}/recent)
    res_other_recent = match(table, "GET", "shop.acme.com", "/api/invoices/recent")
    assert res_other_recent is not None
    assert res_other_recent[0].tool == "list_recent_generic"
    assert res_other_recent[1] == {"resource": "invoices"}

    # Wildcard matches nested paths when nothing more specific applies
    res_wild = match(table, "GET", "shop.acme.com", "/api/v2/catalog/shoes")
    assert res_wild is not None
    assert res_wild[0].tool == "fallback_api"
    assert res_wild[1] == {}


def test_host_scoping_and_origin_specificity() -> None:
    table = parse_route_aliases(
        [
            {
                "method": "GET",
                "origin": None,
                "path_template": "/api/cart",
                "tool": "generic_get_cart",
            },
            {
                "method": "GET",
                "origin": "HTTPS://Shop.Acme.com:443",
                "path_template": "/api/cart",
                "tool": "shop_get_cart",
            },
            {
                "method": "POST",
                "origin": "shop.acme.com",
                "path_template": "/api/cart/items",
                "tool": "add_cart_item",
            },
        ]
    )

    # Specific origin wins over origin=None
    hit_shop = table.match("GET", "shop.acme.com", "/api/cart")
    assert hit_shop is not None
    assert hit_shop[0].tool == "shop_get_cart"

    # Other origin falls back to origin=None
    hit_other = table.match("GET", "other.acme.com", "/api/cart")
    assert hit_other is not None
    assert hit_other[0].tool == "generic_get_cart"

    # Host-scoped route rejects a different host
    assert table.match("POST", "other.acme.com", "/api/cart/items") is None
    assert table.match("POST", None, "/api/cart/items") is None
    assert table.match("POST", "SHOP.ACME.COM:443", "/api/cart/items") is not None


def test_method_matching_and_url_decoding_params() -> None:
    table = parse_route_aliases(
        [
            {
                "method": "PATCH",
                "origin": "shop.acme.com",
                "path_template": "/api/orders/{order_id}/items/{line_id}",
                "tool": "update_order_line",
                "args": {
                    "order_id": {"kind": "path", "ref": "order_id"},
                    "line_id": {"kind": "path", "ref": "line_id"},
                },
            }
        ]
    )

    assert match(table, "GET", "shop.acme.com", "/api/orders/10/items/2") is None
    assert match(table, "DELETE", "shop.acme.com", "/api/orders/10/items/2") is None

    hit = match(table, "patch", "shop.acme.com", "/api/orders/ord-42/items/sku%201")
    assert hit is not None
    alias, params = hit
    assert alias.tool == "update_order_line"
    assert params == {"order_id": "ord-42", "line_id": "sku 1"}

    # Path traversal encoded into a parameter is refused
    assert match(table, "PATCH", "shop.acme.com", "/api/orders/%2e%2e/items/2") is None
    assert match(table, "PATCH", "shop.acme.com", "/api/orders/a%2Fb/items/2") is None


def test_extract_args_all_source_kinds() -> None:
    alias = validate_route_alias(
        {
            "method": "PATCH",
            "origin": "shop.acme.com",
            "path_template": "/api/orders/{id}",
            "tool": "update_order",
            "args": {
                "order_id": {"kind": "path", "ref": "id"},
                "dry_run": {"kind": "query", "ref": "dry_run"},
                "sku": {"kind": "json", "ref": "$.items[0].sku"},
                "channel": {"kind": "header_const", "ref": "web"},
                "missing_opt": {"kind": "query", "ref": "not_sent"},
            },
        }
    )

    extracted = extract_args(
        alias,
        path_params={"id": "42"},
        query="dry_run=true&ignored=1",
        body=b'{"items":[{"sku":"BOOT-9","qty":1}]}',
    )
    assert extracted == {
        "order_id": "42",
        "dry_run": "true",
        "sku": "BOOT-9",
        "channel": "web",
    }

    form_alias = RouteAlias(
        method="POST",
        origin=None,
        path_template="/checkout",
        tool="submit_checkout",
        args={"promo": ArgSource(kind="form", ref="promo_code")},
    )
    assert extract_args(
        form_alias,
        path_params={},
        query=None,
        body=b"promo_code=SAVE10&other=ignored",
    ) == {"promo": "SAVE10"}


def test_graphql_dispatch_alias_validation() -> None:
    table = parse_route_aliases(
        {
            "routes": [
                {
                    "method": "POST",
                    "origin": None,
                    "path_template": "/graphql",
                    "tool": None,
                    "graphql": True,
                }
            ],
            "graphql_ops": {"AddToCart": "add_cart_item"},
        },
        known_tools={"add_cart_item"},
    )
    hit = match(table, "POST", "shop.acme.com", "/graphql")
    assert hit is not None
    assert hit[0].graphql is True
    assert hit[0].tool is None
    assert hit[0].graphql_ops["AddToCart"] == "add_cart_item"


@pytest.mark.parametrize(
    "bad_alias",
    [
        # Invalid method
        {"method": "CONNECT", "origin": None, "path_template": "/a", "tool": "t"},
        {"method": "OPTIONS", "origin": None, "path_template": "/a", "tool": "t"},
        # Invalid path_template
        {"method": "GET", "origin": None, "path_template": "no-slash", "tool": "t"},
        {"method": "GET", "origin": None, "path_template": "/a//b", "tool": "t"},
        {"method": "GET", "origin": None, "path_template": "/a/", "tool": "t"},
        {"method": "GET", "origin": None, "path_template": "/a?x=1", "tool": "t"},
        {"method": "GET", "origin": None, "path_template": "/a/../b", "tool": "t"},
        {"method": "GET", "origin": None, "path_template": "/a/{1bad}", "tool": "t"},
        {"method": "GET", "origin": None, "path_template": "/a/foo{id}", "tool": "t"},
        {"method": "GET", "origin": None, "path_template": "/a/*/*", "tool": "t"},
        {"method": "GET", "origin": None, "path_template": "/a/{id}/{id}", "tool": "t"},
        # Reserved route collisions
        {"method": "GET", "origin": None, "path_template": "/healthz", "tool": "t"},
        {"method": "GET", "origin": None, "path_template": "/{page}", "tool": "t"},
        {"method": "GET", "origin": None, "path_template": "/*", "tool": "t"},
        {"method": "POST", "origin": None, "path_template": "/api/{tool}", "tool": "t"},
        {"method": "POST", "origin": None, "path_template": "/api/*", "tool": "t"},
        {"method": "POST", "origin": None, "path_template": "/*", "tool": "t"},
        # Invalid tool / status / response / unknown keys
        {"method": "GET", "origin": None, "path_template": "/a", "tool": ""},
        {"method": "GET", "origin": None, "path_template": "/a", "tool": "bad tool"},
        {
            "method": "GET",
            "origin": None,
            "path_template": "/a",
            "tool": "t",
            "status_ok": 404,
        },
        {
            "method": "GET",
            "origin": None,
            "path_template": "/a",
            "tool": "t",
            "status_ok": True,
        },
        {
            "method": "GET",
            "origin": None,
            "path_template": "/a",
            "tool": "t",
            "response": "raw_html",
        },
        {
            "method": "GET",
            "origin": None,
            "path_template": "/a",
            "tool": "t",
            "unexpected": 1,
        },
        # Path arg referencing undeclared template param
        {
            "method": "GET",
            "origin": None,
            "path_template": "/orders/{id}",
            "tool": "t",
            "args": {"x": {"kind": "path", "ref": "missing"}},
        },
        # Invalid origin
        {"method": "GET", "origin": "", "path_template": "/a", "tool": "t"},
        {
            "method": "GET",
            "origin": "https://a.com/path",
            "path_template": "/a",
            "tool": "t",
        },
    ],
)
def test_invalid_route_alias_rejected_fail_loud(bad_alias: dict[str, object]) -> None:
    with pytest.raises(RouteAliasError):
        parse_route_aliases([bad_alias])


def test_unknown_tool_and_tool_collision_and_duplicate_route_rejected() -> None:
    with pytest.raises(RouteAliasError, match="unknown tool"):
        parse_route_aliases(
            [
                {
                    "method": "GET",
                    "origin": None,
                    "path_template": "/api/cart",
                    "tool": "missing_tool",
                }
            ],
            known_tools={"get_cart"},
        )

    # POST /api/<existing_tool> collides with built-in POST /api/{tool}
    with pytest.raises(RouteAliasError, match="collides"):
        parse_route_aliases(
            [
                {
                    "method": "POST",
                    "origin": None,
                    "path_template": "/api/create_order",
                    "tool": "create_order",
                }
            ],
            known_tools={"create_order"},
        )

    # Duplicate route shape with different param names collides
    with pytest.raises(RouteAliasError, match="duplicate"):
        parse_route_aliases(
            [
                {
                    "method": "GET",
                    "origin": "shop.acme.com",
                    "path_template": "/api/orders/{id}",
                    "tool": "get_order",
                },
                {
                    "method": "GET",
                    "origin": "shop.acme.com",
                    "path_template": "/api/orders/{order_id}",
                    "tool": "get_order_v2",
                },
            ]
        )


def test_wildcard_and_param_routes_shadowing_builtin_api_tool_are_rejected() -> None:
    """P2-9: POST /{a}/{b} and POST /{a}/* shadow built-in POST /api/{tool}."""
    for template in ("/{section}/{action}", "/{section}/*", "/*"):
        with pytest.raises(RouteAliasError, match="shadows built-in POST /api"):
            parse_route_aliases(
                [{"method": "POST", "path_template": template, "tool": "do_thing"}]
            )


def test_deeply_nested_json_body_raises_route_alias_error_not_recursion_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P2-6: deeply nested JSON never escapes with RecursionError."""
    import fi.alk.harness.url_gym.route_aliases as ra

    table = parse_route_aliases(
        [
            {
                "method": "POST",
                "path_template": "/cart/add",
                "tool": "add_item",
                "args": {"sku": {"kind": "json", "ref": "$.sku"}},
            }
        ]
    )
    matched = table.match("POST", "shop.acme.com", "/cart/add")
    assert matched is not None
    alias, params = matched
    deep = ("[" * 5000) + ("]" * 5000)
    try:
        extracted = extract_args(alias, params, {}, deep)
        assert extracted == {}
    except RouteAliasError:
        pass

    def _boom(_raw: str) -> object:
        raise RecursionError("maximum recursion depth exceeded")

    monkeypatch.setattr(ra.json, "loads", _boom)
    with pytest.raises(RouteAliasError):
        extract_args(alias, params, {}, deep)
