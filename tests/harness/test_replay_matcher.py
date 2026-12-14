"""Unit tests for ``fi.alk.harness.url_gym.replay_matcher``."""

from __future__ import annotations

import json

import pytest

from fi.alk.harness.url_gym.replay_matcher import (
    OFFLINE_NOT_FOUND_HTML,
    REPLAY_MISS_BODY,
    EmptyResultStub,
    InMemoryReplayStore,
    ReplayHit,
    ReplayMatcher,
    ReplayMiss,
    ReplayRequest,
    ReplayRules,
    ReplayStub,
    build_replay_entry,
    canonical_key_for_request,
    canonicalize_query,
    normalize_graphql_query,
    normalize_origin,
    resolve,
)


def test_normalize_origin_lowercases_and_strips_default_ports() -> None:
    assert normalize_origin("HTTPS://Docs.Acme.COM:443") == "docs.acme.com"
    assert normalize_origin("http://Docs.Acme.COM:80") == "docs.acme.com"
    assert normalize_origin("Docs.Acme.COM:443") == "docs.acme.com"
    assert normalize_origin("docs.acme.com:8443") == "docs.acme.com:8443"


def test_exact_match_and_query_ordering() -> None:
    entry = build_replay_entry(
        entry_id=1,
        method="GET",
        origin="docs.acme.com",
        path="/api/items",
        query="b=2&a=1",
        status=200,
    )
    store = InMemoryReplayStore([entry])
    result = resolve(
        store,
        ReplayRequest(
            method="get",
            origin="HTTPS://DOCS.ACME.COM:443",
            path="/api/items",
            query="a=1&b=2",
        ),
    )
    assert isinstance(result, ReplayHit)
    assert result.tier == 1
    assert result.exchange.id == 1


def test_volatile_query_stripping_default_and_custom() -> None:
    rules = ReplayRules(volatile_params=frozenset({"session_nonce", "x_trace_*"}))
    entry = build_replay_entry(
        entry_id=10,
        method="GET",
        origin="shop.acme.com",
        path="/search",
        query="q=boots&page=1",
        rules=rules,
    )
    store = InMemoryReplayStore([entry], rules=rules)

    req = ReplayRequest(
        method="GET",
        origin="shop.acme.com",
        path="/search",
        query=(
            "page=1&utm_source=email&utm_medium=cta&_t=12345&cb=999"
            "&cachebuster=xyz&timestamp=1700000&nonce=abc&_=42"
            "&gclid=g1&fbclid=f1&msclkid=m1&request_id=r1&correlation_id=c1"
            "&session_nonce=s1&x_trace_id=t1&q=boots"
        ),
    )
    res = resolve(store, req)
    assert isinstance(res, ReplayHit)
    assert res.tier == 1
    assert res.exchange.id == 10
    assert canonicalize_query("a=1&_t=2&utm_campaign=fall") == "a=1"


def test_body_hash_distinction_json_form_and_raw() -> None:
    rules = ReplayRules(volatile_json_paths=("$.meta.requestId", "timestamp"))

    # JSON: key order and volatile JSON paths normalized, payload difference preserved
    json_entry_a = build_replay_entry(
        entry_id=1,
        method="POST",
        origin="shop.acme.com",
        path="/api/cart",
        body=json.dumps(
            {"sku": "A1", "qty": 2, "timestamp": 111, "meta": {"requestId": "r1"}}
        ).encode(),
        req_headers={"Content-Type": "application/json"},
        rules=rules,
    )
    json_entry_b = build_replay_entry(
        entry_id=2,
        method="POST",
        origin="shop.acme.com",
        path="/api/cart",
        body=json.dumps({"sku": "B2", "qty": 2}).encode(),
        req_headers={"Content-Type": "application/json"},
        rules=rules,
    )
    # Form-urlencoded: CSRF fields stripped
    form_entry = build_replay_entry(
        entry_id=3,
        method="POST",
        origin="shop.acme.com",
        path="/login",
        body=b"user=alice&csrfmiddlewaretoken=old_tok&authenticity_token=old2",
        req_headers={"Content-Type": "application/x-www-form-urlencoded"},
        rules=rules,
    )
    # Raw binary
    raw_entry = build_replay_entry(
        entry_id=4,
        method="POST",
        origin="shop.acme.com",
        path="/upload",
        body=b"\x00\x01\x02raw",
        req_headers={"Content-Type": "application/octet-stream"},
        rules=rules,
    )
    store = InMemoryReplayStore(
        [json_entry_a, json_entry_b, form_entry, raw_entry],
        rules=rules,
    )

    hit_a = resolve(
        store,
        ReplayRequest(
            method="POST",
            origin="shop.acme.com",
            path="/api/cart",
            body=json.dumps(
                {"qty": 2, "sku": "A1", "timestamp": 999, "meta": {"requestId": "r2"}}
            ).encode(),
            headers={"Content-Type": "application/json; charset=utf-8"},
        ),
    )
    assert isinstance(hit_a, ReplayHit) and hit_a.exchange.id == 1

    hit_b = resolve(
        store,
        ReplayRequest(
            method="POST",
            origin="shop.acme.com",
            path="/api/cart",
            body=b'{"qty":2,"sku":"B2"}',
            headers={"Content-Type": "application/json"},
        ),
    )
    assert isinstance(hit_b, ReplayHit) and hit_b.exchange.id == 2

    miss_c = resolve(
        store,
        ReplayRequest(
            method="POST",
            origin="shop.acme.com",
            path="/api/cart",
            body=b'{"sku":"C3","qty":2}',
            headers={"Content-Type": "application/json"},
        ),
    )
    assert isinstance(miss_c, ReplayMiss)

    hit_form = resolve(
        store,
        ReplayRequest(
            method="POST",
            origin="shop.acme.com",
            path="/login",
            body=b"_csrf=new_tok&user=alice&__RequestVerificationToken=xyz",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        ),
    )
    assert isinstance(hit_form, ReplayHit) and hit_form.exchange.id == 3

    hit_raw = resolve(
        store,
        ReplayRequest(
            method="POST",
            origin="shop.acme.com",
            path="/upload",
            body=b"\x00\x01\x02raw",
            headers={"Content-Type": "application/octet-stream"},
        ),
    )
    assert isinstance(hit_raw, ReplayHit) and hit_raw.exchange.id == 4

    miss_raw = resolve(
        store,
        ReplayRequest(
            method="POST",
            origin="shop.acme.com",
            path="/upload",
            body=b"\x00\x01\x03different",
            headers={"Content-Type": "application/octet-stream"},
        ),
    )
    assert isinstance(miss_raw, ReplayMiss)


def test_graphql_normalization_comments_strings_and_apq() -> None:
    q1 = """
    # Fetch user record
    query GetUser($id: ID!) {
      user(id: $id, note: "hello   # keep this") {
        id,
        name # trailing comment
        bio(text: \"\"\"keep   spaces\"\"\")
      }
    }
    """
    q2 = (
        "query   GetUser ( $id : ID! ) { "
        'user(id:$id note:"hello   # keep this"){id name '
        'bio(text:"""keep   spaces""")} }'
    )
    assert normalize_graphql_query(q1) == normalize_graphql_query(q2)
    assert '"hello   # keep this"' in normalize_graphql_query(q1)
    assert '"""keep   spaces"""' in normalize_graphql_query(q1)

    # POST GraphQL matches across whitespace, comments, key order, volatile vars
    gql_entry = build_replay_entry(
        entry_id=20,
        method="POST",
        origin="api.acme.com",
        path="/graphql",
        body=json.dumps(
            {
                "operationName": "GetUser",
                "query": q1,
                "variables": {
                    "id": "42",
                    "filter": {"a": 1, "b": 2},
                    "clientMutationId": "m-1",
                    "requestId": "req-1",
                    "timestamp": 100,
                },
            }
        ).encode(),
        req_headers={"Content-Type": "application/json"},
    )
    # APQ entry (recorded with query + hash, matched by hash-only request)
    apq_hash = "a" * 64
    apq_entry = build_replay_entry(
        entry_id=21,
        method="POST",
        origin="api.acme.com",
        path="/graphql",
        body=json.dumps(
            {
                "operationName": "ListItems",
                "query": "query ListItems { items { id } }",
                "variables": {"limit": 10},
                "extensions": {
                    "persistedQuery": {"version": 1, "sha256Hash": apq_hash}
                },
            }
        ).encode(),
        req_headers={"Content-Type": "application/json"},
    )
    # GraphQL GET entry
    gql_get_entry = build_replay_entry(
        entry_id=22,
        method="GET",
        origin="api.acme.com",
        path="/graphql",
        query={
            "operationName": "GetUser",
            "query": q1,
            "variables": json.dumps({"id": "7", "requestId": "x"}),
        },
    )
    store = InMemoryReplayStore([gql_entry, apq_entry, gql_get_entry])

    res_post = resolve(
        store,
        ReplayRequest(
            method="POST",
            origin="api.acme.com",
            path="/graphql",
            body=json.dumps(
                {
                    "operationName": "GetUser",
                    "query": q2,
                    "variables": {
                        "filter": {"b": 2, "a": 1},
                        "id": "42",
                        "clientMutationId": "m-999",
                        "requestId": "req-999",
                        "timestamp": 999,
                    },
                }
            ).encode(),
            headers={"Content-Type": "application/json"},
        ),
    )
    assert isinstance(res_post, ReplayHit) and res_post.exchange.id == 20

    res_apq = resolve(
        store,
        ReplayRequest(
            method="POST",
            origin="api.acme.com",
            path="/graphql",
            body=json.dumps(
                {
                    "operationName": "ListItems",
                    "variables": {"limit": 10},
                    "extensions": {
                        "persistedQuery": {"version": 1, "sha256Hash": apq_hash}
                    },
                }
            ).encode(),
            headers={"Content-Type": "application/json"},
        ),
    )
    assert isinstance(res_apq, ReplayHit) and res_apq.exchange.id == 21

    res_get = resolve(
        store,
        ReplayRequest(
            method="GET",
            origin="api.acme.com",
            path="/graphql",
            query={
                "operationName": "GetUser",
                "query": q2,
                "variables": json.dumps({"id": "7", "requestId": "different"}),
                "_t": "987654",
            },
        ),
    )
    assert isinstance(res_get, ReplayHit) and res_get.exchange.id == 22


def test_sequential_cursor_progression_exhaustion_and_reset() -> None:
    entries = [
        build_replay_entry(
            entry_id=101,
            method="GET",
            origin="api.acme.com",
            path="/jobs/1/status",
            seq=0,
            blob_ref="queued",
        ),
        build_replay_entry(
            entry_id=102,
            method="GET",
            origin="api.acme.com",
            path="/jobs/1/status",
            seq=1,
            blob_ref="running",
        ),
        build_replay_entry(
            entry_id=103,
            method="GET",
            origin="api.acme.com",
            path="/jobs/1/status",
            seq=2,
            blob_ref="done",
        ),
    ]
    matcher = ReplayMatcher(InMemoryReplayStore(entries))
    req = ReplayRequest(method="GET", origin="api.acme.com", path="/jobs/1/status")
    cursors: dict[str, int] = {}

    r0 = matcher.resolve(req, cursors)
    r1 = matcher.resolve(req, cursors)
    r2 = matcher.resolve(req, cursors)
    r3 = matcher.resolve(req, cursors)

    assert isinstance(r0, ReplayHit) and r0.exchange.blob_ref == "queued"
    assert isinstance(r1, ReplayHit) and r1.exchange.blob_ref == "running"
    assert isinstance(r2, ReplayHit) and r2.exchange.blob_ref == "done"
    # Exhausted sequence repeats the last recorded response deterministically
    assert isinstance(r3, ReplayHit) and r3.exchange.blob_ref == "done"
    assert r3.cursor_index == 2

    matcher.reset_cursors(cursors)
    assert cursors == {}
    r_after_reset = matcher.resolve(req, cursors)
    assert isinstance(r_after_reset, ReplayHit)
    assert r_after_reset.exchange.blob_ref == "queued"
    assert r_after_reset.cursor_index == 0


def test_tier2_token_sort_and_wildcard_json() -> None:
    rules = ReplayRules(
        token_sort_params=frozenset({"q"}),
        wildcard_volatile_json_paths=("$.items[*].clientId", "*.nonce"),
    )
    search_entry = build_replay_entry(
        entry_id=30,
        method="GET",
        origin="shop.acme.com",
        path="/api/search",
        query="q=red+running+shoes",
        rules=rules,
    )
    post_entry = build_replay_entry(
        entry_id=31,
        method="POST",
        origin="shop.acme.com",
        path="/api/batch",
        body=json.dumps(
            {"items": [{"sku": "X", "clientId": "c1"}], "audit": {"nonce": "n1"}}
        ).encode(),
        req_headers={"Content-Type": "application/json"},
        rules=rules,
    )
    store = InMemoryReplayStore([search_entry, post_entry], rules=rules)

    # Reordered search tokens miss exact lookup and hit rule-key level 2
    res_search = resolve(
        store,
        ReplayRequest(
            method="GET",
            origin="shop.acme.com",
            path="/api/search",
            query="q=SHOES+red+running",
        ),
    )
    assert isinstance(res_search, ReplayHit)
    assert res_search.tier == 2
    assert res_search.exchange.id == 30

    # Wildcard volatile JSON field differs -> misses exact lookup, hits level 2
    res_post = resolve(
        store,
        ReplayRequest(
            method="POST",
            origin="shop.acme.com",
            path="/api/batch",
            body=json.dumps(
                {"items": [{"sku": "X", "clientId": "c999"}], "audit": {"nonce": "n2"}}
            ).encode(),
            headers={"Content-Type": "application/json"},
        ),
    )
    assert isinstance(res_post, ReplayHit)
    assert res_post.tier == 2
    assert res_post.exchange.id == 31


def test_tier3_spa_shell_respects_origin_method_and_accept() -> None:
    shell_app = build_replay_entry(
        entry_id=40,
        method="GET",
        origin="app.acme.com",
        path="/app",
        mime="text/html",
    )
    store = InMemoryReplayStore(
        [],
        spa_shells={("app.acme.com", "/app"): shell_app},
    )

    hit = resolve(
        store,
        ReplayRequest(
            method="GET",
            origin="app.acme.com",
            path="/app/settings/profile",
            headers={"Accept": "text/html,application/xhtml+xml"},
        ),
    )
    assert isinstance(hit, ReplayHit)
    assert hit.tier == 3
    assert hit.exchange.id == 40

    # Non-HTML Accept does NOT get SPA shell
    miss_json = resolve(
        store,
        ReplayRequest(
            method="GET",
            origin="app.acme.com",
            path="/app/settings/profile",
            headers={"Accept": "application/json"},
        ),
    )
    assert isinstance(miss_json, ReplayMiss)

    # Wrong origin does NOT get SPA shell
    wrong_origin = resolve(
        store,
        ReplayRequest(
            method="GET",
            origin="other.acme.com",
            path="/app/settings/profile",
            headers={"Accept": "text/html"},
        ),
    )
    assert isinstance(wrong_origin, ReplayStub)
    assert wrong_origin.kind == "html_not_found"


def test_tier4_nn_off_by_default_and_deterministic_tie_break() -> None:
    e_high_id = build_replay_entry(
        entry_id=55,
        method="GET",
        origin="shop.acme.com",
        path="/api/typeahead",
        query="q=wireless+bluetooth+noise+cancelling+headphones",
    )
    e_low_id = build_replay_entry(
        entry_id=12,
        method="GET",
        origin="shop.acme.com",
        path="/api/typeahead",
        query="q=wireless+bluetooth+noise+cancelling+headphones+pro",
    )
    e_tie_a = build_replay_entry(
        entry_id=70,
        method="GET",
        origin="shop.acme.com",
        path="/api/suggest",
        query="q=alpha+beta+gamma+delta+one",
    )
    e_tie_b = build_replay_entry(
        entry_id=65,
        method="GET",
        origin="shop.acme.com",
        path="/api/suggest",
        query="q=alpha+beta+gamma+delta+two",
    )

    # Off by default -> strict miss
    default_store = InMemoryReplayStore([e_high_id, e_low_id])
    req = ReplayRequest(
        method="GET",
        origin="shop.acme.com",
        path="/api/typeahead",
        query="q=wireless+bluetooth+noise+cancelling",
    )
    assert isinstance(resolve(default_store, req), ReplayMiss)

    # Enabled for specific endpoints only
    nn_rules = ReplayRules(
        enable_nn=True,
        nn_endpoints=("/api/typeahead", "shop.acme.com/api/suggest"),
        nn_threshold=0.8,
    )
    nn_store = InMemoryReplayStore(
        [e_high_id, e_low_id, e_tie_a, e_tie_b],
        rules=nn_rules,
    )

    hit = resolve(nn_store, req)
    assert isinstance(hit, ReplayHit)
    assert hit.tier == 4
    assert hit.exchange.id == 55
    assert hit.similarity == pytest.approx(0.8)

    # Exact Jaccard tie (4/5 = 0.8 each) -> lowest exchange.id wins deterministically
    tie_hit = resolve(
        nn_store,
        ReplayRequest(
            method="GET",
            origin="shop.acme.com",
            path="/api/suggest",
            query="q=alpha+beta+gamma+delta",
        ),
    )
    assert isinstance(tie_hit, ReplayHit)
    assert tie_hit.tier == 4
    assert tie_hit.exchange.id == 65

    # Unrelated endpoint never borrows candidates from /api/typeahead
    unrelated = resolve(
        nn_store,
        ReplayRequest(
            method="GET",
            origin="shop.acme.com",
            path="/api/other",
            query="q=wireless+bluetooth+noise+cancelling",
        ),
    )
    assert isinstance(unrelated, ReplayMiss)


def test_method_and_host_isolation_never_cross_match() -> None:
    entry = build_replay_entry(
        entry_id=1,
        method="GET",
        origin="a.acme.com",
        path="/api/orders",
    )
    store = InMemoryReplayStore([entry])

    assert isinstance(
        resolve(
            store,
            ReplayRequest(method="POST", origin="a.acme.com", path="/api/orders"),
        ),
        ReplayMiss,
    )
    assert isinstance(
        resolve(
            store,
            ReplayRequest(method="GET", origin="b.acme.com", path="/api/orders"),
        ),
        ReplayMiss,
    )
    assert isinstance(
        resolve(
            store,
            ReplayRequest(method="GET", origin="a.acme.com", path="/api/users"),
        ),
        ReplayMiss,
    )


def test_vary_header_disambiguation() -> None:
    html_entry = build_replay_entry(
        entry_id=1,
        method="GET",
        origin="docs.acme.com",
        path="/item/1",
        req_headers={"Accept": "text/html,application/xhtml+xml;q=0.9"},
        resp_headers={"Vary": "Accept", "Content-Type": "text/html"},
    )
    json_entry = build_replay_entry(
        entry_id=2,
        method="GET",
        origin="docs.acme.com",
        path="/item/1",
        req_headers={"Accept": "application/json"},
        resp_headers={"Vary": "Accept", "Content-Type": "application/json"},
    )
    store = InMemoryReplayStore([html_entry, json_entry])

    r_json = resolve(
        store,
        ReplayRequest(
            method="GET",
            origin="docs.acme.com",
            path="/item/1",
            headers={"Accept": "application/json"},
        ),
    )
    assert isinstance(r_json, ReplayHit) and r_json.exchange.id == 2

    r_html = resolve(
        store,
        ReplayRequest(
            method="GET",
            origin="docs.acme.com",
            path="/item/1",
            headers={"Accept": "text/html"},
        ),
    )
    assert isinstance(r_html, ReplayHit) and r_html.exchange.id == 1

    # Unrecorded media type does not silently return JSON/HTML
    r_xml = resolve(
        store,
        ReplayRequest(
            method="GET",
            origin="docs.acme.com",
            path="/item/1",
            headers={"Accept": "application/xml"},
        ),
    )
    assert isinstance(r_xml, ReplayMiss)


def test_strict_offline_miss_policy_stubs_and_explicit_miss() -> None:
    rules = ReplayRules(
        empty_result_stubs=(
            EmptyResultStub(
                path_glob="/api/recommendations/*",
                body=b'{"items":[],"total":0}',
                origin="shop.acme.com",
                method="GET",
            ),
        )
    )
    store = InMemoryReplayStore(
        [],
        rules=rules,
        not_found_pages={"docs.acme.com": b"<html>Custom 404</html>"},
    )

    # Telemetry host -> 204
    tel_host = resolve(
        store,
        ReplayRequest(
            method="POST",
            origin="www.google-analytics.com",
            path="/g/collect",
        ),
    )
    assert isinstance(tel_host, ReplayStub)
    assert tel_host.status == 204
    assert tel_host.kind == "telemetry"

    # Telemetry path on site host -> 204
    tel_path = resolve(
        store,
        ReplayRequest(method="POST", origin="shop.acme.com", path="/beacon/v1"),
    )
    assert isinstance(tel_path, ReplayStub)
    assert tel_path.status == 204
    assert tel_path.kind == "telemetry"

    # Static asset extension -> 404 empty body
    static = resolve(
        store,
        ReplayRequest(method="GET", origin="shop.acme.com", path="/assets/logo.png"),
    )
    assert isinstance(static, ReplayStub)
    assert static.status == 404
    assert static.body == b""
    assert static.kind == "static_miss"

    # Configured empty_result_stub -> stubbed JSON
    empty_stub = resolve(
        store,
        ReplayRequest(
            method="GET",
            origin="shop.acme.com",
            path="/api/recommendations/sku-9",
        ),
    )
    assert isinstance(empty_stub, ReplayStub)
    assert empty_stub.status == 200
    assert empty_stub.body == b'{"items":[],"total":0}'
    assert empty_stub.kind == "empty_result_stub"

    # HTML navigation with captured 404 page
    captured_404 = resolve(
        store,
        ReplayRequest(
            method="GET",
            origin="docs.acme.com",
            path="/missing-doc",
            headers={"Accept": "text/html"},
        ),
    )
    assert isinstance(captured_404, ReplayStub)
    assert captured_404.status == 404
    assert captured_404.body == b"<html>Custom 404</html>"
    assert captured_404.kind == "html_not_found"

    # HTML navigation without captured 404 page -> offline placeholder
    fallback_404 = resolve(
        store,
        ReplayRequest(
            method="GET",
            origin="shop.acme.com",
            path="/missing-page",
            headers={"Accept": "text/html"},
        ),
    )
    assert isinstance(fallback_404, ReplayStub)
    assert fallback_404.status == 404
    assert fallback_404.body == OFFLINE_NOT_FOUND_HTML

    # Unmatched API request -> explicit ReplayMiss
    miss = resolve(
        store,
        ReplayRequest(
            method="GET",
            origin="shop.acme.com",
            path="/api/unrecorded",
            headers={"Accept": "application/json"},
        ),
    )
    assert isinstance(miss, ReplayMiss)
    assert miss.status == 404
    assert miss.body == REPLAY_MISS_BODY
    assert miss.kind == "replay_miss"


def test_trailing_slash_preserved_by_default_and_folded_when_enabled() -> None:
    req_with_slash = ReplayRequest(method="GET", origin="a.com", path="/items/")
    req_without = ReplayRequest(method="GET", origin="a.com", path="/items")

    assert canonical_key_for_request(req_with_slash).path == "/items/"
    assert canonical_key_for_request(req_without).path == "/items"

    fold_rules = ReplayRules(fold_trailing_slash=True)
    assert canonical_key_for_request(req_with_slash, rules=fold_rules).path == "/items"


def test_rest_search_json_with_query_key_is_not_misclassified_as_graphql() -> None:
    """P1-1: REST search bodies like {"query":"shoes","page":1} vs page 2 must differ."""
    p1 = build_replay_entry(
        entry_id=101,
        method="POST",
        origin="shop.acme.com",
        path="/api/search",
        body=b'{"query":"shoes","page":1}',
        req_headers={"Content-Type": "application/json"},
    )
    p2 = build_replay_entry(
        entry_id=102,
        method="POST",
        origin="shop.acme.com",
        path="/api/search",
        body=b'{"query":"shoes","page":2}',
        req_headers={"Content-Type": "application/json"},
    )
    assert p1.body_sig.startswith("json:")
    assert p2.body_sig.startswith("json:")
    assert p1.body_sig != p2.body_sig

    store = InMemoryReplayStore([p1, p2])
    hit1 = resolve(
        store,
        ReplayRequest(
            method="POST",
            origin="shop.acme.com",
            path="/api/search",
            body=b'{"page":1,"query":"shoes"}',
            headers={"Content-Type": "application/json"},
        ),
    )
    hit2 = resolve(
        store,
        ReplayRequest(
            method="POST",
            origin="shop.acme.com",
            path="/api/search",
            body=b'{"page":2,"query":"shoes"}',
            headers={"Content-Type": "application/json"},
        ),
    )
    assert isinstance(hit1, ReplayHit) and hit1.exchange.id == 101
    assert isinstance(hit2, ReplayHit) and hit2.exchange.id == 102


def test_deeply_nested_json_falls_back_to_raw_without_recursion_error() -> None:
    """P2-6: deeply nested JSON never crashes compute_body_sig with RecursionError."""
    from fi.alk.harness.url_gym.replay_matcher import compute_body_sig

    deep = (b"[" * 5000) + (b"]" * 5000)
    sig, folded = compute_body_sig(deep, content_type="application/json")
    assert sig.startswith("raw:")
    assert folded is False
