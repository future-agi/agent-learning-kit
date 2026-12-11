"""Unit tests for the URL-to-Gym track classifier."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from fi.alk.harness.url_gym.blueprint import (
    Exchange,
    MutationProbe,
    Origin,
    ReplaySelfCheck,
    SiteBlueprint,
    UrlGymMode,
    UrlGymTrack,
)
from fi.alk.harness.url_gym.classify import (
    classify_track,
    normalize_path_template,
)


def _bp(**overrides: object) -> SiteBlueprint:
    base: dict[str, object] = {
        "target_url": "https://shop.acme.com/",
        "canonical_slug": "acme-shop",
        "capture_epoch_ms": 1_765_238_400_000,
        "prng_seed": 1337,
        "origins": (Origin(host="shop.acme.com", scheme="https", port=443),),
    }
    base.update(overrides)
    return SiteBlueprint(**base)  # type: ignore[arg-type]


def _exchange(
    ex_id: int,
    *,
    method: str = "GET",
    origin: str = "https://shop.acme.com",
    path: str = "/",
    status: int = 200,
    mime: str = "application/json",
) -> Exchange:
    return Exchange(
        id=ex_id,
        method=method,
        url=f"{origin}{path}",
        origin=origin,
        path=path,
        status=status,
        mime=mime,
    )


def _mutation(
    *,
    method: str = "POST",
    origin: str = "https://shop.acme.com",
    path: str = "/api/cart/add",
) -> MutationProbe:
    return MutationProbe(
        method=method,
        url=f"{origin}{path}",
        origin=origin,
        path=path,
    )


def test_normalize_path_template_collapses_ids() -> None:
    assert normalize_path_template("/api/cart/123") == "/api/cart/{id}"
    assert (
        normalize_path_template(
            "/api/orders/550e8400-e29b-41d4-a716-446655440000/items/42"
        )
        == "/api/orders/{id}/items/{id}"
    )
    assert (
        normalize_path_template("/api/docs/507f1f77bcf86cd799439011/revisions")
        == "/api/docs/{id}/revisions"
    )
    assert normalize_path_template("/api/products?page=2#top") == "/api/products"
    assert normalize_path_template("/") == "/"


def test_read_only_site_classifies_as_replay_and_ignores_telemetry() -> None:
    bp = _bp(
        exchanges=(
            _exchange(0, method="GET", path="/", mime="text/html"),
            _exchange(1, method="GET", path="/api/products"),
            # Telemetry POSTs must not count as domain mutations.
            _exchange(
                2,
                method="POST",
                origin="https://www.google-analytics.com",
                path="/g/collect",
            ),
            _exchange(3, method="POST", path="/telemetry/events"),
        ),
        self_check=ReplaySelfCheck(
            states_checked=5,
            csp_violations=0,
            cache_misses=1,
            total_requests=100,
            max_dhash_delta=4,
        ),
    )

    decision = classify_track(bp)
    assert decision.track is UrlGymTrack.REPLAY
    assert decision.reasons == ("read_only_site",)
    assert decision.mutation_endpoints == ()
    assert decision.overlay_reads == ()
    assert decision.api_miss_rate == pytest.approx(0.01)
    assert decision.csp_violations == 0


def test_bounded_mutations_classify_as_hybrid_with_accurate_overlay_reads() -> None:
    bp = _bp(
        mutations=(
            _mutation(method="POST", path="/api/cart/add"),
            _mutation(method="DELETE", path="/api/cart/123"),
            _mutation(method="DELETE", path="/api/cart/456"),  # collapses with 123
            _mutation(method="POST", path="/api/orders"),
        ),
        exchanges=(
            _exchange(0, method="GET", path="/", mime="text/html"),
            _exchange(1, method="GET", path="/api/cart"),
            _exchange(2, method="GET", path="/api/cart/items"),
            _exchange(3, method="GET", path="/api/orders"),
            _exchange(4, method="GET", path="/api/orders/987"),
            # Unrelated read and static assets must NOT appear in overlay_reads.
            _exchange(5, method="GET", path="/api/products"),
            _exchange(6, method="GET", path="/api/cart/bundle.js", mime="text/javascript"),
            _exchange(7, method="GET", path="/static/app.css", mime="text/css"),
        ),
    )

    decision = classify_track(bp)
    assert decision.track is UrlGymTrack.HYBRID
    assert decision.reasons == ("bounded_mutation_surface",)
    assert decision.mutation_endpoints == (
        "DELETE /api/cart/{id}",
        "POST /api/cart/add",
        "POST /api/orders",
    )
    assert decision.overlay_reads == (
        "GET /api/cart",
        "GET /api/cart/items",
        "GET /api/orders",
        "GET /api/orders/{id}",
    )


def test_hybrid_boundary_eight_vs_nine_mutations() -> None:
    eight_mutations = tuple(
        _mutation(method="POST", path=f"/api/resource{i}") for i in range(8)
    )
    decision_eight = classify_track(_bp(mutations=eight_mutations))
    assert decision_eight.track is UrlGymTrack.HYBRID
    assert decision_eight.reasons == ("bounded_mutation_surface",)
    assert len(decision_eight.mutation_endpoints) == 8

    nine_mutations = tuple(
        _mutation(method="POST", path=f"/api/resource{i}") for i in range(9)
    )
    decision_nine = classify_track(_bp(mutations=nine_mutations))
    assert decision_nine.track is UrlGymTrack.CLONE
    assert decision_nine.reasons == ("wide_mutation_surface",)
    assert len(decision_nine.mutation_endpoints) == 9


def test_mutating_exchanges_also_counted_without_mutation_probes() -> None:
    bp = _bp(
        exchanges=(
            _exchange(0, method="GET", path="/api/v1/todos"),
            _exchange(1, method="PATCH", path="/api/v1/todos/42"),
        )
    )
    decision = classify_track(bp)
    assert decision.track is UrlGymTrack.HYBRID
    assert decision.mutation_endpoints == ("PATCH /api/v1/todos/{id}",)
    assert decision.overlay_reads == ("GET /api/v1/todos",)


def test_realtime_required_forces_clone_first() -> None:
    bp = _bp(
        realtime_required=True,
        self_check=ReplaySelfCheck(
            states_checked=3,
            csp_violations=2,
            cache_misses=50,
            total_requests=100,
            max_dhash_delta=30,
        ),
    )
    decision = classify_track(bp)
    assert decision.track is UrlGymTrack.CLONE
    assert decision.reasons == ("realtime_websocket_required",)
    assert decision.csp_violations == 2
    assert decision.api_miss_rate == pytest.approx(0.5)


def test_csp_violations_force_clone() -> None:
    bp = _bp(
        self_check=ReplaySelfCheck(
            states_checked=4,
            csp_violations=1,
            cache_misses=0,
            total_requests=50,
            max_dhash_delta=0,
        )
    )
    decision = classify_track(bp)
    assert decision.track is UrlGymTrack.CLONE
    assert decision.reasons == ("replay_csp_violations",)
    assert decision.csp_violations == 1


def test_high_miss_rate_and_high_dhash_delta_force_clone() -> None:
    high_miss = _bp(
        self_check=ReplaySelfCheck(
            states_checked=5,
            csp_violations=0,
            cache_misses=6,
            total_requests=100,
            max_dhash_delta=2,
        )
    )
    d_miss = classify_track(high_miss)
    assert d_miss.track is UrlGymTrack.CLONE
    assert d_miss.reasons == ("replay_fidelity_too_low",)
    assert d_miss.api_miss_rate == pytest.approx(0.06)

    high_dhash = _bp(
        self_check=ReplaySelfCheck(
            states_checked=5,
            csp_violations=0,
            cache_misses=0,
            total_requests=100,
            max_dhash_delta=19,
        )
    )
    d_dhash = classify_track(high_dhash)
    assert d_dhash.track is UrlGymTrack.CLONE
    assert d_dhash.reasons == ("replay_fidelity_too_low",)


def _store_body(root: Path, payload: bytes) -> str:
    digest = hashlib.sha256(payload).hexdigest()
    body_path = root / "bodies" / digest[:2] / digest
    body_path.parent.mkdir(parents=True, exist_ok=True)
    body_path.write_bytes(payload)
    return digest


def test_explicit_mode_override_honored_when_feasible() -> None:
    clean_read_only = _bp(
        exchanges=(_exchange(0, method="GET", path="/", mime="text/html"),),
        self_check=ReplaySelfCheck(
            states_checked=2,
            csp_violations=0,
            cache_misses=0,
            total_requests=20,
            max_dhash_delta=2,
        ),
    )
    decision_replay = classify_track(clean_read_only, requested=UrlGymMode.REPLAY)
    assert decision_replay.track is UrlGymTrack.REPLAY
    assert decision_replay.reasons[0] == "explicit_mode_override:replay"

    decision_clone_from_ro = classify_track(clean_read_only, requested="CLONE")
    assert decision_clone_from_ro.track is UrlGymTrack.CLONE
    assert decision_clone_from_ro.reasons[0] == "explicit_mode_override:clone"

    bounded_mut = _bp(
        mutations=(_mutation(method="POST", path="/api/cart/add"),),
        exchanges=(_exchange(0, method="GET", path="/api/cart"),),
        self_check=ReplaySelfCheck(
            states_checked=2,
            csp_violations=0,
            cache_misses=0,
            total_requests=20,
            max_dhash_delta=4,
        ),
    )
    decision_hybrid = classify_track(bounded_mut, requested="hybrid")
    assert decision_hybrid.track is UrlGymTrack.HYBRID
    assert decision_hybrid.reasons[0] == "explicit_mode_override:hybrid"
    assert decision_hybrid.mutation_endpoints == ("POST /api/cart/add",)
    assert decision_hybrid.overlay_reads == ("GET /api/cart",)

    # Clone is always feasible even with realtime, CSP violations, and wide mutations.
    complex_bp = _bp(
        realtime_required=True,
        mutations=tuple(_mutation(path=f"/api/r{i}") for i in range(12)),
        self_check=ReplaySelfCheck(
            states_checked=2,
            csp_violations=3,
            cache_misses=10,
            total_requests=20,
            max_dhash_delta=32,
        ),
    )
    decision_clone = classify_track(complex_bp, requested=UrlGymMode.CLONE)
    assert decision_clone.track is UrlGymTrack.CLONE
    assert decision_clone.reasons[0] == "explicit_mode_override:clone"


def test_explicit_replay_override_rejects_infeasible_blueprints() -> None:
    # Realtime websocket required
    with pytest.raises(ValueError, match="url_gym_mode_infeasible:realtime_websocket_required"):
        classify_track(_bp(realtime_required=True), requested="replay")

    # Domain mutations present
    with pytest.raises(ValueError, match="url_gym_mode_infeasible:mutations_present"):
        classify_track(
            _bp(mutations=(_mutation(method="POST", path="/api/cart/add"),)),
            requested="replay",
        )

    # CSP violations
    with pytest.raises(ValueError, match="url_gym_mode_infeasible:replay_csp_violations"):
        classify_track(
            _bp(
                self_check=ReplaySelfCheck(
                    states_checked=2,
                    csp_violations=1,
                    cache_misses=0,
                    total_requests=20,
                    max_dhash_delta=0,
                )
            ),
            requested=UrlGymMode.REPLAY,
        )

    # High API miss rate
    with pytest.raises(ValueError, match="url_gym_mode_infeasible:replay_api_miss_rate_too_high"):
        classify_track(
            _bp(
                self_check=ReplaySelfCheck(
                    states_checked=2,
                    csp_violations=0,
                    cache_misses=2,
                    total_requests=20,
                    max_dhash_delta=0,
                )
            ),
            requested="replay",
        )

    # High dHash delta
    with pytest.raises(ValueError, match="url_gym_mode_infeasible:replay_dhash_delta_too_high"):
        classify_track(
            _bp(
                self_check=ReplaySelfCheck(
                    states_checked=2,
                    csp_violations=0,
                    cache_misses=0,
                    total_requests=20,
                    max_dhash_delta=19,
                )
            ),
            requested="replay",
        )


def test_explicit_hybrid_override_rejects_infeasible_blueprints() -> None:
    with pytest.raises(ValueError, match="url_gym_mode_infeasible:realtime_websocket_required"):
        classify_track(_bp(realtime_required=True), requested="hybrid")

    wide_mutations = tuple(_mutation(path=f"/api/r{i}") for i in range(9))
    with pytest.raises(ValueError, match="url_gym_mode_infeasible:wide_mutation_surface"):
        classify_track(_bp(mutations=wide_mutations), requested="hybrid")

    with pytest.raises(ValueError, match="url_gym_mode_infeasible:replay_csp_violations"):
        classify_track(
            _bp(
                self_check=ReplaySelfCheck(
                    states_checked=2,
                    csp_violations=2,
                    cache_misses=0,
                    total_requests=20,
                    max_dhash_delta=0,
                )
            ),
            requested="hybrid",
        )


@pytest.mark.parametrize(
    ("body", "mime"),
    [
        (b'<html><body><button onclick="submitForm()">Go</button></body></html>', "text/html"),
        (b'<html><body><a href="javascript:void(0)">Link</a></body></html>', "text/html"),
        (b"<html><body><script>eval('1+1')</script></body></html>", "text/html"),
        (b"const fn = new Function('a', 'return a + 1');", "application/javascript"),
    ],
)
def test_static_csp_scan_without_self_check_forces_clone(
    tmp_path: Path, body: bytes, mime: str
) -> None:
    ref = _store_body(tmp_path, body)
    bp = _bp(
        self_check=None,
        exchanges=(
            Exchange(
                id=0,
                method="GET",
                url="https://shop.acme.com/app",
                origin="https://shop.acme.com",
                path="/app",
                status=200,
                mime=mime,
                resp_body_ref=ref,
            ),
        ),
    )

    decision = classify_track(bp, blueprint_root=tmp_path)
    assert decision.csp_violations > 0
    assert decision.track is UrlGymTrack.CLONE
    assert decision.reasons == ("replay_csp_violations",)

    with pytest.raises(ValueError, match="url_gym_mode_infeasible:replay_csp_violations"):
        classify_track(bp, requested="replay", blueprint_root=tmp_path)


def test_static_csp_scan_allows_clean_html_and_js_without_self_check(tmp_path: Path) -> None:
    html_ref = _store_body(
        tmp_path,
        b'<html><body><button data-action="go">Go</button><script>const x = 1;</script></body></html>',
    )
    js_ref = _store_body(tmp_path, b"export function greet(name) { return 'hi ' + name; }")
    bp = _bp(
        self_check=None,
        exchanges=(
            Exchange(
                id=0,
                method="GET",
                url="https://shop.acme.com/",
                origin="https://shop.acme.com",
                path="/",
                status=200,
                mime="text/html",
                resp_body_ref=html_ref,
            ),
            Exchange(
                id=1,
                method="GET",
                url="https://shop.acme.com/app.js",
                origin="https://shop.acme.com",
                path="/app.js",
                status=200,
                mime="application/javascript",
                resp_body_ref=js_ref,
            ),
        ),
    )

    decision = classify_track(bp, blueprint_root=tmp_path)
    assert decision.csp_violations == 0
    assert decision.track is UrlGymTrack.REPLAY
    assert decision.reasons == ("read_only_site",)


def test_static_csp_scan_fails_closed_on_missing_or_truncated_html_and_js_bodies(
    tmp_path: Path,
) -> None:
    """P1-13: Missing body ref, missing body file on disk, or truncated capture MUST fail closed."""
    # 1. HTML exchange with status=200 and resp_body_ref=None -> fail closed
    bp_none_ref = _bp(
        self_check=None,
        exchanges=(
            Exchange(
                id=0,
                method="GET",
                url="https://shop.acme.com/",
                origin="https://shop.acme.com",
                path="/",
                status=200,
                mime="text/html",
                resp_body_ref=None,
            ),
        ),
    )
    dec_none = classify_track(bp_none_ref, blueprint_root=tmp_path)
    assert dec_none.csp_violations >= 1
    assert dec_none.track is UrlGymTrack.CLONE
    assert dec_none.reasons == ("replay_csp_violations",)
    with pytest.raises(ValueError, match="url_gym_mode_infeasible:replay_csp_violations"):
        classify_track(bp_none_ref, requested="replay", blueprint_root=tmp_path)

    # 2. JS exchange whose resp_body_ref file is missing on disk -> fail closed
    missing_digest = hashlib.sha256(b"never-written-js").hexdigest()
    bp_missing_file = _bp(
        self_check=None,
        exchanges=(
            Exchange(
                id=0,
                method="GET",
                url="https://shop.acme.com/app.js",
                origin="https://shop.acme.com",
                path="/app.js",
                status=200,
                mime="application/javascript",
                resp_body_ref=missing_digest,
            ),
        ),
    )
    dec_missing = classify_track(bp_missing_file, blueprint_root=tmp_path)
    assert dec_missing.csp_violations >= 1
    assert dec_missing.track is UrlGymTrack.CLONE
    assert dec_missing.reasons == ("replay_csp_violations",)
    with pytest.raises(ValueError, match="url_gym_mode_infeasible:replay_csp_violations"):
        classify_track(bp_missing_file, requested="replay", blueprint_root=tmp_path)

    # 3. Oversized/truncated HTML or JS body (> _MAX_CSP_SCAN_BODY_BYTES) -> fail closed
    from fi.alk.harness.url_gym.classify import _MAX_CSP_SCAN_BODY_BYTES

    oversized_js_ref = _store_body(
        tmp_path,
        b"const x = 1;\n" + (b" " * _MAX_CSP_SCAN_BODY_BYTES) + b"eval('1');",
    )
    bp_truncated_body = _bp(
        self_check=None,
        exchanges=(
            Exchange(
                id=0,
                method="GET",
                url="https://shop.acme.com/huge.js",
                origin="https://shop.acme.com",
                path="/huge.js",
                status=200,
                mime="application/javascript",
                resp_body_ref=oversized_js_ref,
            ),
        ),
    )
    dec_trunc = classify_track(bp_truncated_body, blueprint_root=tmp_path)
    assert dec_trunc.csp_violations >= 1
    assert dec_trunc.track is UrlGymTrack.CLONE
    assert dec_trunc.reasons == ("replay_csp_violations",)
    with pytest.raises(ValueError, match="url_gym_mode_infeasible:replay_csp_violations"):
        classify_track(bp_truncated_body, requested="replay", blueprint_root=tmp_path)

    # 3b. Frontier truncation (bp.truncated=True when max_states reached) with intact bodies still replays
    clean_html_ref = _store_body(tmp_path, b"<html><body><p>Clean</p></body></html>")
    bp_frontier_capped = _bp(
        self_check=None,
        truncated=True,
        exchanges=(
            Exchange(
                id=0,
                method="GET",
                url="https://shop.acme.com/",
                origin="https://shop.acme.com",
                path="/",
                status=200,
                mime="text/html",
                resp_body_ref=clean_html_ref,
            ),
        ),
    )
    dec_frontier = classify_track(bp_frontier_capped, blueprint_root=tmp_path)
    assert dec_frontier.csp_violations == 0
    assert dec_frontier.track is UrlGymTrack.REPLAY

    # 4. Non-body responses (304/204/302/HEAD) with resp_body_ref=None do NOT fail closed
    bp_no_body_ok = _bp(
        self_check=None,
        exchanges=(
            Exchange(
                id=0,
                method="GET",
                url="https://shop.acme.com/",
                origin="https://shop.acme.com",
                path="/",
                status=200,
                mime="text/html",
                resp_body_ref=clean_html_ref,
            ),
            Exchange(
                id=1,
                method="GET",
                url="https://shop.acme.com/cached.js",
                origin="https://shop.acme.com",
                path="/cached.js",
                status=304,
                mime="application/javascript",
                resp_body_ref=None,
            ),
            Exchange(
                id=2,
                method="HEAD",
                url="https://shop.acme.com/",
                origin="https://shop.acme.com",
                path="/",
                status=200,
                mime="text/html",
                resp_body_ref=None,
            ),
        ),
    )
    dec_ok = classify_track(bp_no_body_ok, blueprint_root=tmp_path)
    assert dec_ok.csp_violations == 0
    assert dec_ok.track is UrlGymTrack.REPLAY


def test_unknown_mode_raises_value_error() -> None:
    bp = _bp()
    with pytest.raises(ValueError, match="Unknown UrlGymMode"):
        classify_track(bp, requested="invalid_mode")
    with pytest.raises(ValueError, match="Unknown UrlGymMode"):
        classify_track(bp, requested="")
