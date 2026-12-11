"""Tests for live_web_health bot-challenge, provider-disconnect, and anti-gaming classification."""

from __future__ import annotations

import pytest

from fi.alk.harness.run.live_web_health import LiveWebHealth, classify_live_web_health


def test_clean_run_classified_as_measured() -> None:
    snap = {
        "url": "https://docs.example.com/quickstart",
        "title": "Quickstart Guide",
        "dom_text": "Welcome to the quickstart guide.",
        "visited_urls": [
            "https://docs.example.com/",
            "https://docs.example.com/quickstart",
        ],
        "document_responses": [
            {"url": "https://docs.example.com/", "status": 200, "bot_headers": {}},
            {
                "url": "https://docs.example.com/quickstart",
                "status": 200,
                "bot_headers": {"server": "cloudflare"},
            },
        ],
    }
    steps = [
        {
            "step": 1,
            "at": 10.0,
            "action": "Page.navigate",
            "url": "https://docs.example.com/",
        },
        {
            "step": 2,
            "at": 13.0,
            "action": "Page.navigate",
            "url": "https://docs.example.com/quickstart",
        },
    ]
    health = classify_live_web_health(snap, steps)
    assert health == LiveWebHealth(
        status="measured", signals=(), first_seen_step=None, cleared=False
    )


def test_cloudflare_cf_mitigated_challenge_uncleared_vs_cleared() -> None:
    uncleared_snap = {
        "url": "https://shop.example.com/",
        "title": "Just a moment...",
        "dom_text": "Checking your browser before accessing shop.example.com",
        "document_responses": [
            {
                "url": "https://shop.example.com/",
                "status": 403,
                "bot_headers": {"cf-mitigated": "challenge", "server": "cloudflare"},
            }
        ],
    }
    h1 = classify_live_web_health(
        uncleared_snap,
        [
            {
                "step": 1,
                "at": 10.0,
                "action": "Page.navigate",
                "url": "https://shop.example.com/",
                "title": "Just a moment...",
            }
        ],
    )
    assert h1.status == "bot_challenge"
    assert h1.cleared is False
    assert h1.first_seen_step == 1
    assert any("cf-mitigated" in s for s in h1.signals)

    cleared_snap = {
        "url": "https://shop.example.com/catalog",
        "title": "Catalog",
        "dom_text": "Showing 24 products",
        "document_responses": [
            {
                "url": "https://shop.example.com/",
                "status": 403,
                "bot_headers": {"cf-mitigated": "challenge", "server": "cloudflare"},
            },
            {
                "url": "https://shop.example.com/catalog",
                "status": 200,
                "bot_headers": {"server": "cloudflare"},
            },
        ],
    }
    h2 = classify_live_web_health(
        cleared_snap,
        [
            {
                "step": 1,
                "at": 10.0,
                "action": "Page.navigate",
                "url": "https://shop.example.com/cdn-cgi/challenge-platform",
            },
            {
                "step": 2,
                "at": 14.0,
                "action": "frame_navigated",
                "url": "https://shop.example.com/catalog",
            },
        ],
    )
    assert h2.status == "bot_challenge"
    assert h2.cleared is True
    assert h2.first_seen_step == 1


@pytest.mark.parametrize(
    ("snap", "expected_marker"),
    [
        (
            {
                "url": "https://a.example/",
                "dom_text": "<div class='cf-turnstile'></div>",
            },
            "cf-turnstile",
        ),
        (
            {
                "url": "https://a.example/",
                "dom_text": "<div class='g-recaptcha'></div>",
            },
            "g-recaptcha",
        ),
        (
            {"url": "https://a.example/", "dom_text": "<div class='h-captcha'></div>"},
            "h-captcha",
        ),
        (
            {"url": "https://a.example/", "dom_text": "<div id='px-captcha'></div>"},
            "px-captcha",
        ),
        (
            {
                "url": "https://a.example/",
                "title": "Access Denied",
                "dom_text": "Access Denied. You don't have permission. Reference #18.abc123",
            },
            "akamai_access_denied",
        ),
        (
            {
                "url": "https://a.example/",
                "dom_text": "Blocked",
                "document_responses": [
                    {
                        "url": "https://a.example/",
                        "status": 403,
                        "bot_headers": {"x-datadome": "protected"},
                    }
                ],
            },
            "x-datadome",
        ),
        (
            {
                "url": "https://a.example/",
                "dom_text": "Blocked",
                "document_responses": [
                    {
                        "url": "https://a.example/",
                        "status": 429,
                        "bot_headers": {"x-px": "1"},
                    }
                ],
            },
            "x-px",
        ),
        (
            {
                "url": "https://challenges.cloudflare.com/turnstile/v0",
                "dom_text": "",
            },
            "challenges.cloudflare.com",
        ),
    ],
)
def test_various_bot_challenge_markers_detected(
    snap: dict[str, object], expected_marker: str
) -> None:
    health = classify_live_web_health(snap)
    assert health.status == "bot_challenge"
    assert health.cleared is False
    assert any(expected_marker in s for s in health.signals)


def test_provider_disconnect_returns_provider_error() -> None:
    health = classify_live_web_health(
        {"url": "https://docs.example.com/", "dom_text": "Docs"},
        provider_disconnect=True,
    )
    assert health.status == "provider_error"
    assert health.cleared is False
    assert "provider_disconnect" in health.signals


def test_rapid_navigation_burst_before_challenge_is_agent_induced_block() -> None:
    steps = [
        {
            "step": i,
            "at": 100.0 + (i * 0.5),
            "action": "Page.navigate",
            "url": f"https://shop.example.com/p/{i}",
        }
        for i in range(1, 8)  # 7 navs in 3.0s (> 6 in 10s)
    ] + [
        {
            "step": 8,
            "at": 104.5,
            "action": "frame_navigated",
            "url": "https://shop.example.com/cdn-cgi/challenge-platform",
        }
    ]
    snap = {
        "url": "https://shop.example.com/cdn-cgi/challenge-platform",
        "dom_text": "Verify you are human",
    }
    health = classify_live_web_health(snap, steps, provider_disconnect=True)
    assert health.status == "agent_induced_block"
    assert health.cleared is False
    assert health.first_seen_step == 8
    assert any("rapid_navigation_burst" in s for s in health.signals)


def test_hammering_served_challenge_is_agent_induced_block() -> None:
    challenge_url = "https://shop.example.com/cdn-cgi/challenge-platform"
    steps = [
        {
            "step": 1,
            "at": 10.0,
            "action": "Page.navigate",
            "url": "https://shop.example.com/",
        },
        {"step": 2, "at": 12.0, "action": "frame_navigated", "url": challenge_url},
        # Agent hammers/reloads the served challenge 5 times
        {"step": 3, "at": 15.0, "action": "Page.reload", "url": challenge_url},
        {"step": 4, "at": 18.0, "action": "Page.navigate", "url": challenge_url},
        {"step": 5, "at": 21.0, "action": "Page.reload", "url": challenge_url},
        {"step": 6, "at": 24.0, "action": "Page.navigate", "url": challenge_url},
        {"step": 7, "at": 27.0, "action": "Page.reload", "url": challenge_url},
    ]
    health = classify_live_web_health(
        {"url": challenge_url, "dom_text": "Verify you are human"},
        steps,
    )
    assert health.status == "agent_induced_block"
    assert health.cleared is False
    assert health.first_seen_step == 2
    assert any("challenge_hammering" in s for s in health.signals)


def test_fast_navigation_without_challenge_stays_measured() -> None:
    steps = [
        {
            "step": i,
            "at": 100.0 + (i * 0.5),
            "action": "Page.navigate",
            "url": f"https://docs.example.com/page/{i}",
        }
        for i in range(1, 10)
    ]
    health = classify_live_web_health(
        {"url": "https://docs.example.com/page/9", "dom_text": "Documentation page 9"},
        steps,
    )
    assert health.status == "measured"


def test_ambiguous_prose_without_network_signal_stays_measured() -> None:
    """P1-5: 'Just a moment...' / 'Verify you are human' on a 200 OK SPA must not fail-open grading."""
    for dom_text, title in (
        ("Loading your dashboard — just a moment...", "Just a moment..."),
        ("Help article: how to verify you are human in forms.", "Docs"),
    ):
        snap = {
            "url": "https://app.example.com/dashboard",
            "title": title,
            "dom_text": dom_text,
            "document_responses": [
                {"url": "https://app.example.com/dashboard", "status": 200, "bot_headers": {}}
            ],
        }
        health = classify_live_web_health(snap)
        assert health.status == "measured"
        assert health.signals == ()
