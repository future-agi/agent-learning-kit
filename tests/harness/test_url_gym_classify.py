"""Unit tests for the URL-to-Gym track classifier."""

from __future__ import annotations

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


def test_explicit_mode_override_honored_and_populates_diagnostics() -> None:
    bp = _bp(
        mutations=(_mutation(method="POST", path="/api/cart/add"),),
        exchanges=(_exchange(0, method="GET", path="/api/cart"),),
        self_check=ReplaySelfCheck(
            states_checked=2,
            csp_violations=1,
            cache_misses=2,
            total_requests=20,
            max_dhash_delta=5,
        ),
    )

    decision_hybrid = classify_track(bp, requested="hybrid")
    assert decision_hybrid.track is UrlGymTrack.HYBRID
    assert decision_hybrid.reasons[0] == "explicit_mode_override:hybrid"
    assert "replay_csp_violations" in decision_hybrid.reasons
    assert decision_hybrid.mutation_endpoints == ("POST /api/cart/add",)
    assert decision_hybrid.overlay_reads == ("GET /api/cart",)
    assert decision_hybrid.api_miss_rate == pytest.approx(0.1)
    assert decision_hybrid.csp_violations == 1

    decision_replay = classify_track(bp, requested=UrlGymMode.REPLAY)
    assert decision_replay.track is UrlGymTrack.REPLAY
    assert decision_replay.reasons[0] == "explicit_mode_override:replay"

    decision_clone = classify_track(bp, requested="CLONE")
    assert decision_clone.track is UrlGymTrack.CLONE
    assert decision_clone.reasons[0] == "explicit_mode_override:clone"


def test_unknown_mode_raises_value_error() -> None:
    bp = _bp()
    with pytest.raises(ValueError, match="Unknown UrlGymMode"):
        classify_track(bp, requested="invalid_mode")
    with pytest.raises(ValueError, match="Unknown UrlGymMode"):
        classify_track(bp, requested="")
