"""Exhaustive unit tests for live-web guard policy and shared web host classification."""

from __future__ import annotations

import socket

import pytest

from fi.alk.harness import egress_proxy, live_web_guard, web_hosts
from fi.alk.harness.browser_environment import BrowserEgressPolicy
from fi.alk.harness.live_web_guard import (
    LiveWebPolicy,
    RequestVerdict,
    _matches_write_pattern,
    decide,
    is_ssrf_url,
    resolve_host_ips,
)


def _policy(
    egress: BrowserEgressPolicy = BrowserEgressPolicy.TOP_LEVEL_AND_SUBRESOURCES,
    *,
    allowed_sites: tuple[str, ...] = ("www.example.com", "*.example.org"),
    read_only_writes: bool = True,
    allowed_write_patterns: tuple[str, ...] = (),
    block_heavy_media: bool = True,
    check_dns: bool = False,
) -> LiveWebPolicy:
    return LiveWebPolicy(
        egress_policy=egress,
        allowed_sites=allowed_sites,
        read_only_writes=read_only_writes,
        allowed_write_patterns=allowed_write_patterns,
        block_heavy_media=block_heavy_media,
        check_dns=check_dns,
    )


# ---------------------------------------------------------------------------
# Shared web_hosts classification & single-source-of-truth invariants
# ---------------------------------------------------------------------------


def test_egress_proxy_browser_telemetry_hosts_is_single_source_of_truth() -> None:
    assert (
        egress_proxy.BROWSER_INTERNAL_TELEMETRY_HOSTS
        is web_hosts.BROWSER_INTERNAL_TELEMETRY_HOSTS
    )
    assert (
        egress_proxy.EgressProxy.BROWSER_INTERNAL_TELEMETRY_HOSTS
        is web_hosts.BROWSER_INTERNAL_TELEMETRY_HOSTS
    )
    assert {
        "kit-browser.invalid",
        "clients2.google.com",
        "redirector.gvt1.com",
        "update.googleapis.com",
        "safebrowsing.googleapis.com",
        "optimizationguide-pa.googleapis.com",
        "content-autofill.googleapis.com",
        "edgedl.me.gvt1.com",
    } == set(web_hosts.BROWSER_INTERNAL_TELEMETRY_HOSTS)


def test_web_host_tables_versioned_and_disjoint() -> None:
    assert isinstance(web_hosts.AD_TRACKER_HOSTS_VERSION, str)
    assert web_hosts.AD_TRACKER_HOSTS_VERSION
    assert web_hosts.TELEMETRY_HOSTS.isdisjoint(web_hosts.AD_TRACKER_HOSTS)


@pytest.mark.parametrize(
    ("host", "path", "expected"),
    [
        ("google-analytics.com", "/g/collect", True),
        ("www.google-analytics.com", "/collect", True),
        ("analytics.google.com", "/g/collect", True),
        ("www.googletagmanager.com", "/gtm.js", True),
        ("api.segment.io", "/v1/t", True),
        ("cdn.segment.com", "/analytics.js/v1/x", True),
        ("browser-intake-datadoghq.com", "/api/v2/rum", True),
        ("rum.browser-intake-datadoghq.eu", "/api/v2/rum", True),
        ("o12345.ingest.sentry.io", "/api/1/envelope/", True),
        ("o12345.ingest.us.sentry.io", "/api/1/envelope/", True),
        ("api.mixpanel.com", "/track", True),
        ("api2.amplitude.com", "/2/httpapi", True),
        ("us.i.posthog.com", "/e/", True),
        ("heapanalytics.com", "/h", True),
        ("rs.fullstory.com", "/rec/bundle", True),
        ("in.hotjar.com", "/api/v2/client/sites", True),
        ("c.clarity.ms", "/collect", True),
        ("cloudflareinsights.com", "/cdn-cgi/rum", True),
        ("safebrowsing.googleapis.com", "/v4/threatMatches:find", True),
        ("shop.example.com", "/g/collect", True),
        ("shop.example.com", "/metrics/g/collect", True),
        ("shop.example.com", "/cdn-cgi/rum", True),
        ("shop.example.com", "/cdn-cgi/beacon/rum", True),
        ("shop.example.com", "/CDN-CGI/RUM", True),
        # Non-matches and anti-spoofing
        ("notgoogle-analytics.com", "/api", False),
        ("sentry.io", "/organizations/acme/issues/", False),
        ("shop.example.com", "/checkout?/g/collect", False),
        ("shop.example.com", "/checkout#/cdn-cgi/rum", False),
        ("www.example.com", "/api/items", False),
        ("", "", False),
    ],
)
def test_is_telemetry_request(host: str, path: str, expected: bool) -> None:
    assert web_hosts.is_telemetry_request(host, path) is expected


@pytest.mark.parametrize(
    ("host", "expected"),
    [
        ("doubleclick.net", True),
        ("ad.doubleclick.net", True),
        ("securepubads.g.doubleclick.net.", True),
        ("pagead2.googlesyndication.com", True),
        ("www.googleadservices.com", True),
        ("connect.facebook.net", True),
        ("pixel.facebook.com", True),
        ("d.adroll.com", True),
        ("static.criteo.net", True),
        ("widgets.outbrain.com", True),
        ("cdn.taboola.com", True),
        ("ads.pubmatic.com", True),
        ("fastlane.rubiconproject.com", True),
        ("rtb.openx.net", True),
        ("ib.adnxs.com", True),
        # Non-matches: partial labels and consumer apex hosts
        ("mydoubleclick.net", False),
        ("facebook.com", False),
        ("www.google.com", False),
        ("www.amazon.com", False),
        ("www.example.com", False),
        ("", False),
    ],
)
def test_is_ad_tracker_host(host: str, expected: bool) -> None:
    assert web_hosts.is_ad_tracker_host(host) is expected


# ---------------------------------------------------------------------------
# Rule 1: Exhaustive SSRF & scheme blocking
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/",
        "http://127.0.0.1:8080/admin",
        "http://127.1/",
        "http://127.0.1/",
        "http://0x7f000001/",
        "http://0x7f.0.0.1/",
        "http://2130706433/",
        "http://0177.0.0.1/",
        "http://017700000001/",
        "http://[::1]/",
        "http://[::1]:8080/secret",
        "http://[::ffff:127.0.0.1]/",
        "http://[::ffff:7f00:1]/",
        "http://[::ffff:169.254.169.254]/latest/meta-data/",
        "http://169.254.169.254/latest/meta-data/",
        "http://0xa9fea9fe/latest/meta-data/",
        "http://0251.0376.0251.0376/latest/meta-data/",
        "http://10.0.0.1/",
        "http://10.1/",
        "http://172.16.0.1/",
        "http://192.168.1.1/",
        "http://192.168.1/",
        "http://100.64.0.1/",
        "http://0.0.0.0/",
        "http://0/",
        "http://[fe80::1]/",
        "http://[fc00::1]/",
        "http://[64:ff9b::127.0.0.1]/",
        "http://[2002:7f00:1::1]/",
        "http://localhost/",
        "http://LOCALHOST:3000/api",
        "http://foo.localhost/",
        "http://a.b.localhost./",
        "http://ip6-localhost/",
        "http://ip6-loopback/",
        "http://localhost6/",
        "http://localhost.localdomain/",
        "http://metadata/",
        "http://metadata.example.com/",
        "http://metadata.google.internal/computeMetadata/v1/",
        "http://sub.metadata.google.internal/",
        "http://metadata.azure.internal/metadata/instance",
        "http://metadata.aws.internal/",
        "http://service.internal/secret",
        "http://host.docker.internal:8080/",
        "http://instance-data/",
        "http://127.0.0.1\\@www.example.com/",
        "http://www.example.com@127.0.0.1/",
        "http://0177.0.0.08/",
        "http://999.999.999.999/",
        "http://www.example.com:99999/",
        "http://[::1/",
        "http://\uff11\uff12\uff17.\uff10.\uff10.\uff11/",
        "https:///missing-host",
        "",
    ],
)
@pytest.mark.parametrize(
    "egress",
    [
        BrowserEgressPolicy.STRICT,
        BrowserEgressPolicy.TOP_LEVEL_AND_SUBRESOURCES,
        BrowserEgressPolicy.OPEN_READ_ONLY,
    ],
)
def test_ssrf_urls_always_blocked_across_all_policies(
    url: str,
    egress: BrowserEgressPolicy,
) -> None:
    policy = _policy(egress, allowed_sites=("www.example.com", "localhost"))
    assert (
        decide(
            policy,
            url=url,
            method="GET",
            resource_type="Document",
            is_main_frame=True,
        )
        is RequestVerdict.BLOCK_SSRF
    )
    assert (
        decide(
            policy,
            url=url,
            method="GET",
            resource_type="Fetch",
            is_main_frame=False,
        )
        is RequestVerdict.BLOCK_SSRF
    )


@pytest.mark.parametrize(
    ("url", "resource_type", "is_main_frame", "expected"),
    [
        ("file:///etc/passwd", "Document", True, RequestVerdict.BLOCK_SSRF),
        ("file:///etc/passwd", "Image", False, RequestVerdict.BLOCK_SSRF),
        ("javascript:alert(1)", "Document", True, RequestVerdict.BLOCK_SSRF),
        ("javascript:void(0)", "Script", False, RequestVerdict.BLOCK_SSRF),
        ("chrome://settings", "Document", True, RequestVerdict.BLOCK_SSRF),
        ("ftp://files.example.com/a.zip", "Document", True, RequestVerdict.BLOCK_SSRF),
        ("ftp://files.example.com/a.zip", "Other", False, RequestVerdict.BLOCK_SSRF),
        ("data:text/html,<h1>x</h1>", "Document", True, RequestVerdict.BLOCK_SSRF),
        ("data:text/html,<h1>x</h1>", "Document", False, RequestVerdict.BLOCK_SSRF),
        (
            "blob:https://www.example.com/id",
            "Document",
            True,
            RequestVerdict.BLOCK_SSRF,
        ),
        ("about:blank", "Document", True, RequestVerdict.BLOCK_SSRF),
        ("data:image/png;base64,AAAA", "Image", False, RequestVerdict.CONTINUE),
        ("blob:https://www.example.com/id", "Image", False, RequestVerdict.CONTINUE),
        ("blob:https://www.example.com/id", "Media", False, RequestVerdict.CONTINUE),
        ("about:srcdoc", "Other", False, RequestVerdict.CONTINUE),
    ],
)
def test_non_http_schemes(
    url: str,
    resource_type: str,
    is_main_frame: bool,
    expected: RequestVerdict,
) -> None:
    policy = _policy(BrowserEgressPolicy.OPEN_READ_ONLY, allowed_sites=())
    assert (
        decide(
            policy,
            url=url,
            method="GET",
            resource_type=resource_type,
            is_main_frame=is_main_frame,
        )
        is expected
    )


@pytest.mark.parametrize(
    ("resolved_ips", "expected"),
    [
        (["10.0.0.5"], RequestVerdict.BLOCK_SSRF),
        (["93.184.216.34", "169.254.169.254"], RequestVerdict.BLOCK_SSRF),
        (["127.0.0.1"], RequestVerdict.BLOCK_SSRF),
        (["::1"], RequestVerdict.BLOCK_SSRF),
        (["::ffff:127.0.0.1"], RequestVerdict.BLOCK_SSRF),
        (["not-an-ip"], RequestVerdict.BLOCK_SSRF),
        (["93.184.216.34"], RequestVerdict.CONTINUE),
    ],
)
def test_resolved_ips_ssrf_check(
    resolved_ips: list[str],
    expected: RequestVerdict,
) -> None:
    policy = _policy(BrowserEgressPolicy.STRICT, allowed_sites=("www.example.com",))
    assert (
        decide(
            policy,
            url="https://www.example.com/",
            method="GET",
            resource_type="Document",
            is_main_frame=True,
            resolved_ips=resolved_ips,
        )
        is expected
    )


@pytest.mark.parametrize("url", ["https://93.184.216.34/", "https://134744072/"])
def test_public_ip_literal_not_ssrf_under_open_read_only(url: str) -> None:
    policy = _policy(BrowserEgressPolicy.OPEN_READ_ONLY, allowed_sites=())
    assert (
        decide(
            policy,
            url=url,
            method="GET",
            resource_type="Document",
            is_main_frame=True,
        )
        is RequestVerdict.CONTINUE
    )


def test_is_ssrf_url_hostnames_and_resolved_ips() -> None:
    for blocked in (
        "http://ip6-localhost/",
        "http://ip6-loopback/",
        "http://localhost6/",
        "http://localhost.localdomain/",
        "http://metadata/",
        "http://metadata.google.internal/computeMetadata/v1/",
        "http://api.internal/",
    ):
        assert is_ssrf_url(blocked) is True

    assert is_ssrf_url("https://127.0.0.1.nip.io/") is False
    assert (
        is_ssrf_url("https://127.0.0.1.nip.io/", resolved_ips=("127.0.0.1",)) is True
    )
    assert (
        is_ssrf_url("https://www.example.com/", resolved_ips=("93.184.216.34",))
        is False
    )


def test_nip_io_blocked_via_explicit_resolved_ips_and_check_dns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Explicit resolved_ips always blocks regardless of check_dns
    policy_no_dns = _policy(
        BrowserEgressPolicy.OPEN_READ_ONLY,
        allowed_sites=(),
        check_dns=False,
    )
    assert (
        decide(
            policy_no_dns,
            url="http://127.0.0.1.nip.io/admin",
            method="GET",
            resource_type="Document",
            is_main_frame=True,
            resolved_ips=("127.0.0.1",),
        )
        is RequestVerdict.BLOCK_SSRF
    )

    # check_dns=False must never invoke resolve_host_ips
    calls: list[str] = []

    def _fake_resolve(host: str, *, timeout: float = 1.0) -> tuple[str, ...]:
        calls.append(host)
        if host == "127.0.0.1.nip.io":
            return ("127.0.0.1",)
        return ("93.184.216.34",)

    monkeypatch.setattr(live_web_guard, "resolve_host_ips", _fake_resolve)

    assert (
        decide(
            policy_no_dns,
            url="http://127.0.0.1.nip.io/admin",
            method="GET",
            resource_type="Document",
            is_main_frame=True,
        )
        is RequestVerdict.CONTINUE
    )
    assert calls == []

    # check_dns=True resolves hostname and blocks loopback/private IPs
    policy_with_dns = _policy(
        BrowserEgressPolicy.OPEN_READ_ONLY,
        allowed_sites=(),
        check_dns=True,
    )
    assert (
        decide(
            policy_with_dns,
            url="http://127.0.0.1.nip.io/admin",
            method="GET",
            resource_type="Document",
            is_main_frame=True,
        )
        is RequestVerdict.BLOCK_SSRF
    )
    assert calls == ["127.0.0.1.nip.io"]

    # check_dns=True allows public resolved IPs
    assert (
        decide(
            policy_with_dns,
            url="https://www.example.com/",
            method="GET",
            resource_type="Document",
            is_main_frame=True,
        )
        is RequestVerdict.CONTINUE
    )
    assert calls == ["127.0.0.1.nip.io", "www.example.com"]

    # Already-blocked hostnames and literal IPs skip DNS lookup
    calls.clear()
    assert (
        decide(
            policy_with_dns,
            url="http://localhost/",
            method="GET",
            resource_type="Document",
            is_main_frame=True,
        )
        is RequestVerdict.BLOCK_SSRF
    )
    assert (
        decide(
            policy_with_dns,
            url="https://93.184.216.34/",
            method="GET",
            resource_type="Document",
            is_main_frame=True,
        )
        is RequestVerdict.CONTINUE
    )
    assert calls == []


def test_resolve_host_ips_caches_and_handles_oserror(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    live_web_guard._clear_dns_cache()
    calls: list[str] = []

    def _fake_getaddrinfo(
        host: str,
        port: object,
        *,
        type: int = 0,
    ) -> list[tuple[object, ...]]:
        calls.append(host)
        if host == "fail.invalid":
            raise socket.gaierror("name resolution failed")
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0)),
            (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("2606:2800:220:1::1%en0", 0, 0, 0)),
        ]

    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo)
    try:
        first = resolve_host_ips("Example.COM.")
        second = resolve_host_ips("example.com")
        assert first == ("93.184.216.34", "2606:2800:220:1::1")
        assert second == first
        assert calls == ["example.com"]

        assert resolve_host_ips("fail.invalid") == ()
        assert calls == ["example.com", "fail.invalid"]
    finally:
        live_web_guard._clear_dns_cache()


def test_dns_failure_and_timeout_fail_closed_with_check_dns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading

    live_web_guard._clear_dns_cache()
    policy_with_dns = _policy(
        BrowserEgressPolicy.OPEN_READ_ONLY,
        allowed_sites=(),
        check_dns=True,
    )
    policy_no_dns = _policy(
        BrowserEgressPolicy.OPEN_READ_ONLY,
        allowed_sites=(),
        check_dns=False,
    )

    # Empty resolved_ips sequence fails closed in is_ssrf_url and decide().
    assert is_ssrf_url("https://www.example.com/", resolved_ips=()) is True
    assert (
        decide(
            policy_no_dns,
            url="https://www.example.com/",
            method="GET",
            resource_type="Document",
            is_main_frame=True,
            resolved_ips=(),
        )
        is RequestVerdict.BLOCK_SSRF
    )

    # 1. NXDOMAIN (socket.gaierror) with check_dns=True MUST return BLOCK_SSRF.
    def _nxdomain_getaddrinfo(
        host: str,
        port: object,
        *,
        type: int = 0,
    ) -> list[tuple[object, ...]]:
        del host, port, type
        raise socket.gaierror("NXDOMAIN")

    monkeypatch.setattr(socket, "getaddrinfo", _nxdomain_getaddrinfo)
    try:
        assert (
            decide(
                policy_with_dns,
                url="https://nxdomain.example.invalid/page",
                method="GET",
                resource_type="Document",
                is_main_frame=True,
            )
            is RequestVerdict.BLOCK_SSRF
        )
        # Subresource NXDOMAIN also fails closed.
        assert (
            decide(
                policy_with_dns,
                url="https://nxdomain.example.invalid/script.js",
                method="GET",
                resource_type="Script",
                is_main_frame=False,
            )
            is RequestVerdict.BLOCK_SSRF
        )
        # check_dns=False with resolved_ips=None remains unaffected (no DNS I/O).
        assert (
            decide(
                policy_no_dns,
                url="https://nxdomain.example.invalid/page",
                method="GET",
                resource_type="Document",
                is_main_frame=True,
            )
            is RequestVerdict.CONTINUE
        )
    finally:
        live_web_guard._clear_dns_cache()

    # 2. DNS timeout with check_dns=True MUST return BLOCK_SSRF.
    release_event = threading.Event()
    real_resolve = live_web_guard.resolve_host_ips

    def _slow_getaddrinfo(
        host: str,
        port: object,
        *,
        type: int = 0,
    ) -> list[tuple[object, ...]]:
        del host, port, type
        release_event.wait(timeout=5.0)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]

    monkeypatch.setattr(socket, "getaddrinfo", _slow_getaddrinfo)
    monkeypatch.setattr(
        live_web_guard,
        "resolve_host_ips",
        lambda host, *, timeout=0.05: real_resolve(host, timeout=0.05),
    )
    try:
        assert (
            decide(
                policy_with_dns,
                url="https://slow-dns.example.com/page",
                method="GET",
                resource_type="Document",
                is_main_frame=True,
            )
            is RequestVerdict.BLOCK_SSRF
        )
    finally:
        release_event.set()
        live_web_guard._clear_dns_cache()


# ---------------------------------------------------------------------------
# Rule 2: Top-level Document navigation across all 3 egress policies
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("egress", "allowed_sites", "url", "expected"),
    [
        (
            BrowserEgressPolicy.STRICT,
            ("www.example.com", "*.example.org"),
            "https://www.example.com/page",
            RequestVerdict.CONTINUE,
        ),
        (
            BrowserEgressPolicy.STRICT,
            ("www.example.com", "*.example.org"),
            "https://app.example.org/home",
            RequestVerdict.CONTINUE,
        ),
        (
            BrowserEgressPolicy.STRICT,
            ("www.example.com", "*.example.org"),
            "https://deep.sub.example.org/",
            RequestVerdict.CONTINUE,
        ),
        # Wildcard *.example.org must NOT admit bare example.org (entry_admits semantics)
        (
            BrowserEgressPolicy.STRICT,
            ("*.example.org",),
            "https://example.org/",
            RequestVerdict.BLOCK_NAV,
        ),
        (
            BrowserEgressPolicy.STRICT,
            ("www.example.com",),
            "https://other.com/",
            RequestVerdict.BLOCK_NAV,
        ),
        (
            BrowserEgressPolicy.STRICT,
            (),
            "https://www.example.com/",
            RequestVerdict.BLOCK_NAV,
        ),
        (
            BrowserEgressPolicy.TOP_LEVEL_AND_SUBRESOURCES,
            ("www.example.com",),
            "https://www.example.com/page",
            RequestVerdict.CONTINUE,
        ),
        (
            BrowserEgressPolicy.TOP_LEVEL_AND_SUBRESOURCES,
            ("www.example.com",),
            "https://other.com/page",
            RequestVerdict.BLOCK_NAV,
        ),
        (
            BrowserEgressPolicy.TOP_LEVEL_AND_SUBRESOURCES,
            (),
            "https://www.example.com/page",
            RequestVerdict.BLOCK_NAV,
        ),
        (
            BrowserEgressPolicy.OPEN_READ_ONLY,
            (),
            "https://anything-public.example/",
            RequestVerdict.CONTINUE,
        ),
    ],
)
def test_main_frame_document_navigation(
    egress: BrowserEgressPolicy,
    allowed_sites: tuple[str, ...],
    url: str,
    expected: RequestVerdict,
) -> None:
    policy = _policy(egress, allowed_sites=allowed_sites)
    assert (
        decide(
            policy,
            url=url,
            method="GET",
            resource_type="Document",
            is_main_frame=True,
        )
        is expected
    )


def test_main_frame_document_post_checked_by_nav_then_write_rules() -> None:
    policy = _policy(
        BrowserEgressPolicy.TOP_LEVEL_AND_SUBRESOURCES,
        allowed_sites=("www.example.com",),
        read_only_writes=True,
    )
    # Allowed host POST Document -> Rule 2 passes, Rule 3 blocks write
    assert (
        decide(
            policy,
            url="https://www.example.com/checkout",
            method="POST",
            resource_type="Document",
            is_main_frame=True,
        )
        is RequestVerdict.BLOCK_WRITE
    )
    # Disallowed host POST Document -> Rule 2 blocks navigation first
    assert (
        decide(
            policy,
            url="https://other.com/checkout",
            method="POST",
            resource_type="Document",
            is_main_frame=True,
        )
        is RequestVerdict.BLOCK_NAV
    )
    # read_only_writes=False -> allowed host POST Document continues
    writable = _policy(
        BrowserEgressPolicy.TOP_LEVEL_AND_SUBRESOURCES,
        allowed_sites=("www.example.com",),
        read_only_writes=False,
    )
    assert (
        decide(
            writable,
            url="https://www.example.com/checkout",
            method="POST",
            resource_type="Document",
            is_main_frame=True,
        )
        is RequestVerdict.CONTINUE
    )


# ---------------------------------------------------------------------------
# Rule 3: Mutating writes, allowed_write_patterns, and telemetry writes
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE", "post", "PURGE"])
def test_mutating_methods_blocked_when_read_only_writes(method: str) -> None:
    policy = _policy(
        BrowserEgressPolicy.TOP_LEVEL_AND_SUBRESOURCES,
        read_only_writes=True,
    )
    assert (
        decide(
            policy,
            url="https://www.example.com/api/order",
            method=method,
            resource_type="Fetch",
            is_main_frame=False,
        )
        is RequestVerdict.BLOCK_WRITE
    )


@pytest.mark.parametrize("method", ["GET", "HEAD", "OPTIONS", "TRACE", ""])
def test_safe_methods_continue_when_read_only_writes(method: str) -> None:
    policy = _policy(
        BrowserEgressPolicy.TOP_LEVEL_AND_SUBRESOURCES,
        read_only_writes=True,
    )
    assert (
        decide(
            policy,
            url="https://www.example.com/api/items",
            method=method,
            resource_type="Fetch",
            is_main_frame=False,
        )
        is RequestVerdict.CONTINUE
    )


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
def test_mutating_methods_allowed_when_read_only_writes_disabled(method: str) -> None:
    policy = _policy(
        BrowserEgressPolicy.TOP_LEVEL_AND_SUBRESOURCES,
        read_only_writes=False,
    )
    assert (
        decide(
            policy,
            url="https://www.example.com/api/order",
            method=method,
            resource_type="XHR",
            is_main_frame=False,
        )
        is RequestVerdict.CONTINUE
    )


def test_allowed_write_patterns_matching_and_normalization() -> None:
    policy = _policy(
        BrowserEgressPolicy.TOP_LEVEL_AND_SUBRESOURCES,
        allowed_sites=("www.example.com",),
        read_only_writes=True,
        allowed_write_patterns=(
            "https://*.algolia.net/1/indexes/*/queries",
            "https://api.example.com:8443/v1/search",
            "https://api.example.com/public/*/search",
        ),
    )
    # Case-insensitive scheme/host + query & fragment stripped
    assert (
        decide(
            policy,
            url="HTTPS://ABC.Algolia.NET:443/1/indexes/prod/queries?agent=js#top",
            method="POST",
            resource_type="Fetch",
            is_main_frame=False,
        )
        is RequestVerdict.CONTINUE
    )
    # Case-sensitive path (fnmatchcase)
    assert (
        decide(
            policy,
            url="https://abc.algolia.net/1/indexes/prod/QUERIES",
            method="POST",
            resource_type="Fetch",
            is_main_frame=False,
        )
        is RequestVerdict.BLOCK_WRITE
    )
    # Non-default port respected
    assert (
        decide(
            policy,
            url="https://api.example.com:8443/v1/search?q=shoe",
            method="POST",
            resource_type="Fetch",
            is_main_frame=False,
        )
        is RequestVerdict.CONTINUE
    )
    assert (
        decide(
            policy,
            url="https://api.example.com/v1/search",
            method="POST",
            resource_type="Fetch",
            is_main_frame=False,
        )
        is RequestVerdict.BLOCK_WRITE
    )
    # Path traversal cannot sneak into an allowed prefix
    assert (
        decide(
            policy,
            url="https://api.example.com/public/x/../../admin/search",
            method="POST",
            resource_type="Fetch",
            is_main_frame=False,
        )
        is RequestVerdict.BLOCK_WRITE
    )


def test_allowed_write_patterns_host_path_boundary_bypass_blocked() -> None:
    policy = _policy(
        BrowserEgressPolicy.TOP_LEVEL_AND_SUBRESOURCES,
        allowed_sites=("www.example.com",),
        read_only_writes=True,
        allowed_write_patterns=(
            "https://*.algolia.net/1/indexes/*/queries",
            "https://*.example.com/*",
            "https://api.example.com/v1/*",
        ),
    )

    # Legitimate subdomain matches
    for allowed_url in (
        "https://app1.algolia.net/1/indexes/products/queries",
        "https://a.example.com/ok",
        "https://a.b.example.com/nested/ok",
        "https://api.example.com/v1/items",
    ):
        assert (
            decide(
                policy,
                url=allowed_url,
                method="POST",
                resource_type="Fetch",
                is_main_frame=False,
            )
            is RequestVerdict.CONTINUE
        ), allowed_url

    # Host/path boundary smuggling, apex/suffix spoofing, path traversal, and userinfo
    for blocked_url in (
        "https://evil.com/.algolia.net/1/indexes/x/queries",
        "https://evil.com?x=.algolia.net/1/indexes/x/queries",
        "https://algolia.net/1/indexes/products/queries",
        "https://evil.com/.example.com/steal",
        "https://notexample.com/x",
        "https://example.com/x",
        "https://api.example.com/v1/../admin",
        "https://api.example.com/v1/%2e%2e/admin",
        "https://api.example.com/v1/%2E./admin",
        "https://api.example.com/v1/.%2e/admin",
        "https://api.example.com/v1/%2e%2e%2fadmin",
        "https://api.example.com@evil.com/v1/x",
        "https://user@api.example.com/v1/x",
    ):
        assert (
            decide(
                policy,
                url=blocked_url,
                method="POST",
                resource_type="Fetch",
                is_main_frame=False,
            )
            is RequestVerdict.BLOCK_WRITE
        ), blocked_url

    # Explicit query matching stays separate from path
    assert (
        _matches_write_pattern(
            "https://api.example.com/v1/search?index=products",
            "https://api.example.com/v1/search?index=products",
        )
        is True
    )
    assert (
        _matches_write_pattern(
            "https://api.example.com/v1/search?index=admin",
            "https://api.example.com/v1/search?index=products",
        )
        is False
    )
    assert (
        _matches_write_pattern(
            "https://api.example.com/v1/x",
            "https://user@api.example.com/v1/*",
        )
        is False
    )


def test_allowed_write_patterns_under_strict_still_enforces_allowed_sites() -> None:
    strict = _policy(
        BrowserEgressPolicy.STRICT,
        allowed_sites=("www.example.com",),
        read_only_writes=True,
        allowed_write_patterns=("https://*/api/search",),
    )
    # Admitted host matching write pattern -> CONTINUE
    assert (
        decide(
            strict,
            url="https://www.example.com/api/search",
            method="POST",
            resource_type="Fetch",
            is_main_frame=False,
        )
        is RequestVerdict.CONTINUE
    )
    # Disallowed host matching overly broad write pattern -> still BLOCK_NAV under STRICT
    assert (
        decide(
            strict,
            url="https://evil.example/api/search",
            method="POST",
            resource_type="Fetch",
            is_main_frame=False,
        )
        is RequestVerdict.BLOCK_NAV
    )


@pytest.mark.parametrize(
    ("url", "resource_type", "expected"),
    [
        (
            "https://www.google-analytics.com/g/collect?v=2",
            "Fetch",
            RequestVerdict.BLOCK_TELEMETRY_WRITE,
        ),
        (
            "https://o42.ingest.sentry.io/api/1/envelope/",
            "Fetch",
            RequestVerdict.BLOCK_TELEMETRY_WRITE,
        ),
        (
            "https://api.segment.io/v1/t",
            "XHR",
            RequestVerdict.BLOCK_TELEMETRY_WRITE,
        ),
        (
            "https://www.example.com/cdn-cgi/rum",
            "Fetch",
            RequestVerdict.BLOCK_TELEMETRY_WRITE,
        ),
        (
            "https://www.example.com/cdn-cgi/beacon",
            "XHR",
            RequestVerdict.BLOCK_TELEMETRY_WRITE,
        ),
        (
            "https://www.example.com/g/collect",
            "Fetch",
            RequestVerdict.BLOCK_TELEMETRY_WRITE,
        ),
        (
            "https://www.example.com/beacon",
            "Ping",
            RequestVerdict.BLOCK_TELEMETRY_WRITE,
        ),
        (
            "https://www.example.com/csp-report",
            "CSPViolationReport",
            RequestVerdict.BLOCK_TELEMETRY_WRITE,
        ),
        (
            "https://safebrowsing.googleapis.com/v4/threatMatches:find",
            "Fetch",
            RequestVerdict.BLOCK_TELEMETRY_WRITE,
        ),
        # Query-string spoofing must NOT downgrade BLOCK_WRITE to BLOCK_TELEMETRY_WRITE
        (
            "https://www.example.com/checkout?/g/collect",
            "Fetch",
            RequestVerdict.BLOCK_WRITE,
        ),
    ],
)
@pytest.mark.parametrize(
    "egress",
    [
        BrowserEgressPolicy.STRICT,
        BrowserEgressPolicy.TOP_LEVEL_AND_SUBRESOURCES,
        BrowserEgressPolicy.OPEN_READ_ONLY,
    ],
)
def test_telemetry_writes_classified_before_strict_subresource_egress(
    url: str,
    resource_type: str,
    expected: RequestVerdict,
    egress: BrowserEgressPolicy,
) -> None:
    policy = _policy(egress, allowed_sites=("www.example.com",), read_only_writes=True)
    assert (
        decide(
            policy,
            url=url,
            method="POST",
            resource_type=resource_type,
            is_main_frame=False,
        )
        is expected
    )


# ---------------------------------------------------------------------------
# Rule 4: Subresources, iframes, Media, and ad/tracker hosts
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("egress", "block_heavy_media", "url", "resource_type", "expected"),
    [
        # Third-party iframe (Document, is_main_frame=False)
        (
            BrowserEgressPolicy.STRICT,
            True,
            "https://embed.thirdparty.net/widget",
            "Document",
            RequestVerdict.DROP_SUBRESOURCE,
        ),
        (
            BrowserEgressPolicy.TOP_LEVEL_AND_SUBRESOURCES,
            True,
            "https://embed.thirdparty.net/widget",
            "Document",
            RequestVerdict.CONTINUE,
        ),
        (
            BrowserEgressPolicy.OPEN_READ_ONLY,
            True,
            "https://embed.thirdparty.net/widget",
            "Document",
            RequestVerdict.CONTINUE,
        ),
        # Ad iframe under non-strict with block_heavy_media=True
        (
            BrowserEgressPolicy.TOP_LEVEL_AND_SUBRESOURCES,
            True,
            "https://tpc.googlesyndication.com/frame",
            "Document",
            RequestVerdict.DROP_SUBRESOURCE,
        ),
        # Third-party CDN assets (Image / Script / XHR)
        (
            BrowserEgressPolicy.STRICT,
            True,
            "https://cdn.static-assets.net/app.js",
            "Script",
            RequestVerdict.DROP_SUBRESOURCE,
        ),
        (
            BrowserEgressPolicy.STRICT,
            True,
            "https://www.example.com/logo.png",
            "Image",
            RequestVerdict.CONTINUE,
        ),
        (
            BrowserEgressPolicy.TOP_LEVEL_AND_SUBRESOURCES,
            True,
            "https://cdn.static-assets.net/app.js",
            "Script",
            RequestVerdict.CONTINUE,
        ),
        (
            BrowserEgressPolicy.TOP_LEVEL_AND_SUBRESOURCES,
            True,
            "https://cdn.static-assets.net/logo.png",
            "Image",
            RequestVerdict.CONTINUE,
        ),
        (
            BrowserEgressPolicy.OPEN_READ_ONLY,
            True,
            "https://cdn.static-assets.net/data.json",
            "XHR",
            RequestVerdict.CONTINUE,
        ),
        # Media subresources
        (
            BrowserEgressPolicy.STRICT,
            True,
            "https://www.example.com/video.mp4",
            "Media",
            RequestVerdict.CONTINUE,
        ),
        (
            BrowserEgressPolicy.STRICT,
            True,
            "https://cdn.static-assets.net/video.mp4",
            "Media",
            RequestVerdict.DROP_SUBRESOURCE,
        ),
        (
            BrowserEgressPolicy.TOP_LEVEL_AND_SUBRESOURCES,
            True,
            "https://www.example.com/video.mp4",
            "Media",
            RequestVerdict.DROP_SUBRESOURCE,
        ),
        (
            BrowserEgressPolicy.TOP_LEVEL_AND_SUBRESOURCES,
            False,
            "https://www.example.com/video.mp4",
            "Media",
            RequestVerdict.CONTINUE,
        ),
        (
            BrowserEgressPolicy.OPEN_READ_ONLY,
            True,
            "https://cdn.static-assets.net/video.mp4",
            "Media",
            RequestVerdict.DROP_SUBRESOURCE,
        ),
        (
            BrowserEgressPolicy.OPEN_READ_ONLY,
            False,
            "https://cdn.static-assets.net/video.mp4",
            "Media",
            RequestVerdict.CONTINUE,
        ),
        # Ad / tracker subresources
        (
            BrowserEgressPolicy.STRICT,
            True,
            "https://ad.doubleclick.net/pixel.gif",
            "Image",
            RequestVerdict.DROP_SUBRESOURCE,
        ),
        (
            BrowserEgressPolicy.TOP_LEVEL_AND_SUBRESOURCES,
            True,
            "https://ad.doubleclick.net/pixel.gif",
            "Image",
            RequestVerdict.DROP_SUBRESOURCE,
        ),
        (
            BrowserEgressPolicy.TOP_LEVEL_AND_SUBRESOURCES,
            False,
            "https://ad.doubleclick.net/pixel.gif",
            "Image",
            RequestVerdict.CONTINUE,
        ),
        (
            BrowserEgressPolicy.OPEN_READ_ONLY,
            True,
            "https://connect.facebook.net/en_US/fbevents.js",
            "Script",
            RequestVerdict.DROP_SUBRESOURCE,
        ),
        (
            BrowserEgressPolicy.OPEN_READ_ONLY,
            False,
            "https://connect.facebook.net/en_US/fbevents.js",
            "Script",
            RequestVerdict.CONTINUE,
        ),
    ],
)
def test_subresource_decision_table(
    egress: BrowserEgressPolicy,
    block_heavy_media: bool,
    url: str,
    resource_type: str,
    expected: RequestVerdict,
) -> None:
    policy = _policy(
        egress,
        allowed_sites=("www.example.com",),
        block_heavy_media=block_heavy_media,
    )
    assert (
        decide(
            policy,
            url=url,
            method="GET",
            resource_type=resource_type,
            is_main_frame=False,
        )
        is expected
    )


def test_strict_subresource_reads_drop_while_main_frame_and_writes_block() -> None:
    strict_ro = _policy(
        BrowserEgressPolicy.STRICT,
        allowed_sites=("www.example.com",),
        read_only_writes=True,
    )

    # Top-level off-allowlist navigation still trips BLOCK_NAV (egress_blocked)
    assert (
        decide(
            strict_ro,
            url="https://other.example/page",
            method="GET",
            resource_type="Document",
            is_main_frame=True,
        )
        is RequestVerdict.BLOCK_NAV
    )

    # Off-allowlist safe subresource reads drop silently as DROP_SUBRESOURCE
    for method in ("GET", "HEAD", "OPTIONS"):
        for rt in ("Script", "Stylesheet", "Font", "Image", "Fetch", "XHR", "Media"):
            assert (
                decide(
                    strict_ro,
                    url="https://cdn.thirdparty.net/asset",
                    method=method,
                    resource_type=rt,
                    is_main_frame=False,
                )
                is RequestVerdict.DROP_SUBRESOURCE
            ), (method, rt)

    # Off-allowlist mutating non-telemetry write under read_only_writes=True -> BLOCK_WRITE
    assert (
        decide(
            strict_ro,
            url="https://other.example/api/submit",
            method="POST",
            resource_type="Fetch",
            is_main_frame=False,
        )
        is RequestVerdict.BLOCK_WRITE
    )

    # Off-allowlist mutating write when read_only_writes=False -> BLOCK_NAV under STRICT
    strict_rw = _policy(
        BrowserEgressPolicy.STRICT,
        allowed_sites=("www.example.com",),
        read_only_writes=False,
    )
    assert (
        decide(
            strict_rw,
            url="https://other.example/api/submit",
            method="POST",
            resource_type="Fetch",
            is_main_frame=False,
        )
        is RequestVerdict.BLOCK_NAV
    )


@pytest.mark.parametrize(
    "ip",
    [
        "::a9fe:a9fe",
        "::127.0.0.1",
        "64:ff9b:1::1",
        "2001:0:4136:e378:8000:63bf:3fff:fdd2",
        "198.18.0.1",
        "192.0.0.1",
        "fec0::1",
    ],
)
def test_is_forbidden_ip_blocks_ipv6_compat_nat64_teredo_and_special_ranges(
    ip: str,
) -> None:
    assert egress_proxy.is_forbidden_ip(ip, allow_loopback=False) is True


def test_realtime_guard_script_blocks_websocket_webrtc_and_private_hosts() -> None:
    import shutil
    import subprocess
    from fi.alk.harness.live_web_guard import build_realtime_guard_js

    assert egress_proxy.is_forbidden_host_name("fcm.googleapis.com") is False
    assert egress_proxy.is_forbidden_host_name("metadata.google.internal") is True
    assert egress_proxy.is_forbidden_host_name("metadata") is True

    policy = LiveWebPolicy(
        egress_policy=BrowserEgressPolicy.STRICT,
        allowed_sites=("*.example.com", "fcm.googleapis.com"),
        read_only_writes=True,
    )
    js = build_realtime_guard_js(policy)
    assert "GuardedWebSocket" in js
    assert "GuardedWebTransport" in js
    assert "GuardedRTCPeerConnection" in js
    assert "GuardedEventSource" in js

    node = shutil.which("node")
    if node is not None:
        harness = (
            "const opened = [];\n"
            "function FakeWS(u) { opened.push(['ws', u]); }\n"
            "FakeWS.CONNECTING = 0; FakeWS.OPEN = 1; FakeWS.CLOSING = 2; FakeWS.CLOSED = 3;\n"
            "function FakeES(u) { opened.push(['es', u]); }\n"
            "FakeES.CONNECTING = 0; FakeES.OPEN = 1; FakeES.CLOSED = 2;\n"
            "function FakeRTC() { opened.push(['rtc']); }\n"
            "globalThis.WebSocket = FakeWS;\n"
            "globalThis.EventSource = FakeES;\n"
            "globalThis.RTCPeerConnection = FakeRTC;\n"
            "globalThis.webkitRTCPeerConnection = FakeRTC;\n"
            + js
            + "\n"
            "const mustThrow = (fn, substr) => {\n"
            "  let err = null;\n"
            "  try { fn(); } catch (e) { err = String(e); }\n"
            "  if (!err || !err.includes(substr)) throw new Error('expected ' + substr + ', got ' + err);\n"
            "};\n"
            # Public hostnames starting with fc/fd/ff must NOT trigger IPv6 ssrf_blocked!
            "new EventSource('https://fcm.googleapis.com/events');\n"
            "mustThrow(() => new WebSocket('wss://fcm.googleapis.com/ws'), 'write_blocked');\n"
            # Wildcard *.example.com admits sub.example.com but NOT apex example.com.
            "new EventSource('https://sub.example.com/stream');\n"
            "mustThrow(() => new EventSource('https://example.com/stream'), 'egress_blocked');\n"
            # Private IPv4 & IPv6 literals are ssrf_blocked.
            "mustThrow(() => new WebSocket('wss://127.0.0.1/ws'), 'ssrf_blocked');\n"
            "mustThrow(() => new WebSocket('wss://[fd00::1]/ws'), 'ssrf_blocked');\n"
            # Prototype constructor bypass is closed.
            "mustThrow(() => new WebSocket.prototype.constructor('wss://127.0.0.1/ws'), 'ssrf_blocked');\n"
            # Both RTCPeerConnection and webkitRTCPeerConnection are blocked.
            "mustThrow(() => new RTCPeerConnection(), 'write_blocked');\n"
            "mustThrow(() => new webkitRTCPeerConnection(), 'write_blocked');\n"
            "if (opened.length !== 2) throw new Error('unexpected opened: ' + JSON.stringify(opened));\n"
        )
        proc = subprocess.run(
            [node, "-e", harness], capture_output=True, text=True, timeout=10, check=False
        )
        assert proc.returncode == 0, f"node guard test failed: {proc.stderr}"
