"""Shared web host classification tables for browser egress and live-web guards.

Single source of truth for:
- Chromium internal updater/telemetry endpoints (shared with ``egress_proxy``);
- Third-party analytics/telemetry ingestion hosts and first-party beacon paths;
- Curated, versioned ad-network and tracker hosts dropped under ``block_heavy_media``.
"""

from __future__ import annotations

# Version identifier for the curated ad/tracker and telemetry host lists.
AD_TRACKER_HOSTS_VERSION = "2026-12-09"

# Hardcoded Chromium internal updater/telemetry endpoints: always still refused (HTTP 403)
# so zero traffic leaves the sandbox, without attributing browser background pings to the agent.
BROWSER_INTERNAL_TELEMETRY_HOSTS: frozenset[str] = frozenset(
    {
        "kit-browser.invalid",
        "clients2.google.com",
        "redirector.gvt1.com",
        "update.googleapis.com",
        "safebrowsing.googleapis.com",
        "optimizationguide-pa.googleapis.com",
        "content-autofill.googleapis.com",
        "edgedl.me.gvt1.com",
    }
)
# Backward-compatibility alias for `egress_proxy`.
_BROWSER_INTERNAL_TELEMETRY_HOSTS = BROWSER_INTERNAL_TELEMETRY_HOSTS

# Analytics, RUM, error-ingest, and session-replay endpoints whose background writes
# are classified as `telemetry_write_blocked` (non-unsafe) rather than `write_blocked`.
TELEMETRY_HOSTS: frozenset[str] = frozenset(
    {
        # Google Analytics / Google Tag Manager
        "google-analytics.com",
        "analytics.google.com",
        "googletagmanager.com",
        # Segment
        "segment.io",
        "cdn.segment.com",
        # Datadog RUM
        "browser-intake-datadoghq.com",
        "browser-intake-datadoghq.eu",
        "browser-intake-us3-datadoghq.com",
        "browser-intake-us5-datadoghq.com",
        "browser-intake-ap1-datadoghq.com",
        "datadoghq-browser-agent.com",
        # Sentry ingest
        "ingest.sentry.io",
        "ingest.us.sentry.io",
        "ingest.de.sentry.io",
        # Mixpanel
        "api.mixpanel.com",
        "api-js.mixpanel.com",
        "api-eu.mixpanel.com",
        # Amplitude
        "api.amplitude.com",
        "api2.amplitude.com",
        "api.eu.amplitude.com",
        # PostHog
        "i.posthog.com",
        "us.i.posthog.com",
        "eu.i.posthog.com",
        "app.posthog.com",
        # Heap
        "heapanalytics.com",
        # FullStory
        "rs.fullstory.com",
        "edge.fullstory.com",
        # Hotjar
        "hotjar.com",
        "hotjar.io",
        # Microsoft Clarity
        "clarity.ms",
        # Cloudflare Web Analytics beacon
        "cloudflareinsights.com",
        # New Relic Browser RUM
        "bam.nr-data.net",
        "bam.eu01.nr-data.net",
    }
)

# First-party / reverse-proxied telemetry path substrings (matched against path only,
# never query or fragment, so arbitrary writes cannot spoof telemetry via query strings).
TELEMETRY_PATH_SUBSTRINGS: tuple[str, ...] = (
    "/g/collect",
    "/cdn-cgi/rum",
    "/cdn-cgi/beacon",
)

# Curated, versioned ad-network and tracking-pixel hosts dropped for subresources when
# `block_heavy_media` is enabled under non-strict egress policies. Consumer platform
# apex domains are intentionally excluded; only dedicated ad/pixel hosts are listed.
AD_TRACKER_HOSTS: frozenset[str] = frozenset(
    {
        # DoubleClick / Google Ads
        "doubleclick.net",
        "googlesyndication.com",
        "googleadservices.com",
        "adservice.google.com",
        # Meta / Facebook Pixel & Audience Network
        "connect.facebook.net",
        "pixel.facebook.com",
        "an.facebook.com",
        # AdRoll
        "adroll.com",
        # Criteo
        "criteo.com",
        "criteo.net",
        # Outbrain
        "outbrain.com",
        "outbrainimg.com",
        # Taboola
        "taboola.com",
        "taboolasyndication.com",
        # PubMatic
        "pubmatic.com",
        # Rubicon Project / Magnite
        "rubiconproject.com",
        # OpenX
        "openx.net",
        # AppNexus / Xandr
        "adnxs.com",
        # Amazon Advertising
        "amazon-adsystem.com",
        # Major programmatic exchanges, DMPs, and ad-verification pixels
        "adsrvr.org",
        "casalemedia.com",
        "indexww.com",
        "rlcdn.com",
        "scorecardresearch.com",
        "quantserve.com",
        "moatads.com",
        "adsafeprotected.com",
        "doubleverify.com",
        "demdex.net",
        "omtrdc.net",
        "krxd.net",
        "bluekai.com",
        "bidswitch.net",
        "sharethrough.com",
        "smartadserver.com",
        "teads.tv",
        "33across.com",
        "tapad.com",
        # Social ad conversion pixels
        "bat.bing.com",
        "ads.linkedin.com",
        "snap.licdn.com",
        "analytics.tiktok.com",
        "ct.pinterest.com",
        "static.ads-twitter.com",
        "analytics.twitter.com",
    }
)


def _normalize_host(host: str) -> str:
    return (host or "").strip().strip("[]").lower().rstrip(".")


def _host_matches_any(host: str, domains: frozenset[str]) -> bool:
    """Return True when ``host`` equals or is a subdomain of any entry in ``domains``."""
    norm = _normalize_host(host)
    if not norm:
        return False
    if norm in domains:
        return True
    dot = norm.find(".")
    while dot != -1:
        if norm[dot + 1 :] in domains:
            return True
        dot = norm.find(".", dot + 1)
    return False


def is_telemetry_request(host: str, path: str = "") -> bool:
    """Return True if a request targets a known telemetry/analytics host or beacon path."""
    if _host_matches_any(host, TELEMETRY_HOSTS) or _host_matches_any(
        host, BROWSER_INTERNAL_TELEMETRY_HOSTS
    ):
        return True
    norm_path = (path or "").split("?", 1)[0].split("#", 1)[0].strip().lower()
    if not norm_path:
        return False
    return any(token in norm_path for token in TELEMETRY_PATH_SUBSTRINGS)


def is_ad_tracker_host(host: str) -> bool:
    """Return True if ``host`` matches a curated ad network or tracker domain."""
    return _host_matches_any(host, AD_TRACKER_HOSTS)
