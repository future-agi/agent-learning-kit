"""Validation tests for remote browser metadata, config parsing, and surface conflicts."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from fi.alk.harness.browser_environment import (
    ALLOW_PRIVATE_REMOTE_CDP_ENV,
    BROWSER_FLAGS_INVALID,
    BROWSER_REMOTE_CONFLICT,
    BROWSER_REMOTE_INVALID,
    BROWSER_REMOTE_PROVIDER_UNKNOWN,
    BROWSER_SITES_INVALID,
    HARD_SESSION_CEILING_S,
    BrowserEgressPolicy,
    ProxyMode,
    RemoteBrowserConfig,
    SitesProblem,
    allowed_sites,
    environment_failure,
    job_failure,
    remote_browser_config,
    surface_config,
)
from fi.alk.harness.contract import AgentContract
from fi.alk.harness.job import (
    HarnessJobMetadata,
    RemoteBrowserMetadata,
    RemoteBrowserProxyMetadata,
)

_BROWSER_CONTRACT = {
    "agent": "shopper",
    "one_liner": "Navigates live websites.",
    "modality": "chat",
    "environment_needs": ["browser"],
}


def _browserbase_raw(**overrides) -> dict:
    base = {
        "provider": "browserbase",
        "credential_alias": "BROWSERBASE_API_KEY",
    }
    base.update(overrides)
    return base


def _steel_raw(**overrides) -> dict:
    base = {
        "provider": "steel",
        "credential_alias": "STEEL_API_KEY",
    }
    base.update(overrides)
    return base


def _remote_cdp_raw(**overrides) -> dict:
    base = {
        "provider": "remote_cdp",
        "endpoint": "wss://cdp.example.com/devtools/browser/abc",
    }
    base.update(overrides)
    return base


def _surface_problem(metadata: dict) -> SitesProblem:
    with pytest.raises(SitesProblem) as raised:
        surface_config(metadata)
    return raised.value


def _remote_problem(metadata: dict) -> SitesProblem:
    with pytest.raises(SitesProblem) as raised:
        remote_browser_config(metadata)
    return raised.value


# --- Valid provider configurations ---


@pytest.mark.parametrize(
    "metadata", [None, {}, {"remote_browser": None}, "not a mapping"]
)
def test_absent_or_null_remote_browser_returns_none(metadata):
    assert remote_browser_config(metadata) is None


def test_valid_browserbase_defaults_and_full_options():
    minimal = remote_browser_config({"remote_browser": _browserbase_raw()})
    assert minimal == RemoteBrowserConfig(
        provider="browserbase",
        credential_alias="BROWSERBASE_API_KEY",
        project_id=None,
        endpoint=None,
        session_timeout_s=600,
        stealth="basic",
        verified=False,
        proxy_mode=ProxyMode.NONE,
        proxy_country=None,
        proxy_url_alias=None,
        solve_captcha=False,
        record_session=True,
        block_heavy_media=True,
    )

    full = remote_browser_config(
        {
            "remote_browser": _browserbase_raw(
                project_id="proj-123",
                session_timeout_s=HARD_SESSION_CEILING_S,
                stealth="advanced",
                verified=True,
                proxy={"mode": "provider_residential", "country": "us"},
                solve_captcha=True,
                record_session=False,
                block_heavy_media=False,
            )
        }
    )
    assert full == RemoteBrowserConfig(
        provider="browserbase",
        credential_alias="BROWSERBASE_API_KEY",
        project_id="proj-123",
        endpoint=None,
        session_timeout_s=1800,
        stealth="advanced",
        verified=True,
        proxy_mode=ProxyMode.PROVIDER_RESIDENTIAL,
        proxy_country="US",
        proxy_url_alias=None,
        solve_captcha=True,
        record_session=False,
        block_heavy_media=False,
    )


def test_valid_steel_cloud_and_self_hosted_with_byo_proxy():
    cloud = remote_browser_config({"remote_browser": _steel_raw()})
    assert cloud is not None
    assert cloud.provider == "steel"
    assert cloud.endpoint is None

    self_hosted = remote_browser_config(
        {
            "remote_browser": _steel_raw(
                endpoint="https://steel.example.com",
                session_timeout_s=1,
                stealth="off",
                proxy={"mode": "byo", "country": "gb", "url_alias": "CORP_PROXY_URL"},
            )
        }
    )
    assert self_hosted is not None
    assert self_hosted.endpoint == "https://steel.example.com"
    assert self_hosted.session_timeout_s == 1
    assert self_hosted.stealth == "off"
    assert self_hosted.proxy_mode is ProxyMode.BYO
    assert self_hosted.proxy_country == "GB"
    assert self_hosted.proxy_url_alias == "CORP_PROXY_URL"


def test_valid_remote_cdp_with_optional_credential_alias():
    unauth = remote_browser_config({"remote_browser": _remote_cdp_raw()})
    assert unauth is not None
    assert unauth.provider == "remote_cdp"
    assert unauth.credential_alias == ""
    assert unauth.endpoint == "wss://cdp.example.com/devtools/browser/abc"

    explicit_empty = remote_browser_config(
        {"remote_browser": _remote_cdp_raw(credential_alias="")}
    )
    assert explicit_empty is not None
    assert explicit_empty.credential_alias == ""

    authed = remote_browser_config(
        {"remote_browser": _remote_cdp_raw(credential_alias="CDP_TOKEN")}
    )
    assert authed is not None
    assert authed.credential_alias == "CDP_TOKEN"


# --- Unknown providers & unknown keys (including removed K2 screenshot fields) ---


@pytest.mark.parametrize("provider", ["hyperbrowser", "unknown_provider", "selenium"])
def test_unknown_provider_raises_provider_unknown(provider):
    failure = _remote_problem(
        {"remote_browser": {"provider": provider, "credential_alias": "KEY"}}
    ).failure
    assert failure.code == BROWSER_REMOTE_PROVIDER_UNKNOWN
    assert failure.retryable is False
    assert failure.details["provider"] == provider
    assert "browserbase" in failure.details["known"]


@pytest.mark.parametrize("bad_value", [[], "browserbase", 42, True])
def test_non_mapping_remote_browser_raises_invalid(bad_value):
    failure = _remote_problem({"remote_browser": bad_value}).failure
    assert failure.code == BROWSER_REMOTE_INVALID
    assert failure.details["reason"] == "not_a_mapping"


@pytest.mark.parametrize(
    "extra",
    [
        {"screenshot_format": "jpeg"},
        {"screenshot_quality": 80},
        {"screenshot_format": "png", "screenshot_quality": 90},
        {"allow_private_endpoint": True},
        {"unexpected_key": "value"},
    ],
)
def test_unknown_keys_including_removed_screenshot_fields_rejected(extra):
    payload = _browserbase_raw(**extra)
    failure = _remote_problem({"remote_browser": payload}).failure
    assert failure.code == BROWSER_REMOTE_INVALID
    assert failure.details["reason"] == "unknown_keys"
    assert set(extra).issubset(set(failure.details["keys"]))

    with pytest.raises(ValidationError):
        RemoteBrowserMetadata.model_validate(payload)
    with pytest.raises(ValidationError):
        HarnessJobMetadata.model_validate({"remote_browser": payload})


def test_remote_browser_metadata_round_trips_into_remote_browser_config():
    for raw in (
        _browserbase_raw(
            project_id="proj-1",
            proxy={"mode": "provider_residential", "country": "US"},
        ),
        _steel_raw(
            endpoint="https://steel.example.com",
            proxy={"mode": "byo", "url_alias": "PROXY_URL"},
        ),
        _remote_cdp_raw(),
    ):
        job_meta = HarnessJobMetadata.model_validate(
            {
                "browser_allowed_sites": ["www.example.com"],
                "browser_egress_policy": "top_level_and_subresources",
                "browser_allowed_write_patterns": [
                    "https://*.algolia.net/1/indexes/*/queries"
                ],
                "remote_browser": raw,
            }
        )
        assert job_meta.remote_browser is not None
        parsed = remote_browser_config(
            {"remote_browser": job_meta.remote_browser.model_dump()}
        )
        assert parsed == remote_browser_config({"remote_browser": raw})


def test_remote_browser_proxy_metadata_forbids_extra_keys():
    with pytest.raises(ValidationError):
        RemoteBrowserProxyMetadata.model_validate({"mode": "none", "unknown": 1})


# --- Field validation: credential_alias, timeout, stealth, bools, proxy ---


@pytest.mark.parametrize("alias", [None, "", "   ", 123, True])
def test_cloud_provider_requires_non_empty_credential_alias(alias):
    raw = {"provider": "browserbase"}
    if alias is not None:
        raw["credential_alias"] = alias
    failure = _remote_problem({"remote_browser": raw}).failure
    assert failure.code == BROWSER_REMOTE_INVALID
    assert failure.details["field"] == "credential_alias"


def test_remote_cdp_rejects_non_string_credential_alias():
    failure = _remote_problem(
        {"remote_browser": _remote_cdp_raw(credential_alias=123)}
    ).failure
    assert failure.code == BROWSER_REMOTE_INVALID
    assert failure.details["field"] == "credential_alias"


@pytest.mark.parametrize(
    "bad_timeout", [0, -5, HARD_SESSION_CEILING_S + 1, True, False, "600", 60.5]
)
def test_invalid_session_timeout_raises_remote_invalid(bad_timeout):
    failure = _remote_problem(
        {"remote_browser": _browserbase_raw(session_timeout_s=bad_timeout)}
    ).failure
    assert failure.code == BROWSER_REMOTE_INVALID
    assert failure.details["field"] == "session_timeout_s"


@pytest.mark.parametrize("bad_stealth", ["maximum", "", True, 1])
def test_invalid_stealth_raises_remote_invalid(bad_stealth):
    failure = _remote_problem(
        {"remote_browser": _browserbase_raw(stealth=bad_stealth)}
    ).failure
    assert failure.code == BROWSER_REMOTE_INVALID
    assert failure.details["field"] == "stealth"


@pytest.mark.parametrize(
    "field", ["verified", "solve_captcha", "record_session", "block_heavy_media"]
)
@pytest.mark.parametrize("bad_value", ["true", 1, 0, []])
def test_remote_bool_fields_require_strict_bool(field, bad_value):
    failure = _remote_problem(
        {"remote_browser": _browserbase_raw(**{field: bad_value})}
    ).failure
    assert failure.code == BROWSER_REMOTE_INVALID
    assert failure.details["field"] == field
    assert failure.details["reason"] == "not_a_bool"


@pytest.mark.parametrize(
    ("proxy", "expected_field"),
    [
        ("none", "proxy"),
        ({"mode": "none", "extra": 1}, "proxy"),
        ({"mode": "socks5"}, "proxy.mode"),
        ({"mode": 123}, "proxy.mode"),
        ({"mode": "provider_residential", "country": "USA"}, "proxy.country"),
        ({"mode": "provider_residential", "country": "1A"}, "proxy.country"),
        ({"mode": "byo"}, "proxy.url_alias"),
        ({"mode": "byo", "url_alias": "   "}, "proxy.url_alias"),
        ({"mode": "none", "url_alias": "MY_PROXY"}, "proxy.url_alias"),
        ({"mode": "provider_residential", "url_alias": "MY_PROXY"}, "proxy.url_alias"),
    ],
)
def test_invalid_proxy_config_raises_remote_invalid(proxy, expected_field):
    failure = _remote_problem({"remote_browser": _browserbase_raw(proxy=proxy)}).failure
    assert failure.code == BROWSER_REMOTE_INVALID
    assert failure.details["field"] == expected_field


# --- Endpoint validation & SSRF / private IP enforcement ---


def test_remote_cdp_requires_endpoint():
    failure = _remote_problem({"remote_browser": {"provider": "remote_cdp"}}).failure
    assert failure.code == BROWSER_REMOTE_INVALID
    assert failure.details["field"] == "endpoint"
    assert failure.details["reason"] == "endpoint_required"


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://cdp.example.com/ws",
        "ws://cdp.example.com/ws",
        "ftp://cdp.example.com/ws",
        "file:///etc/passwd",
        "cdp.example.com",
    ],
)
def test_non_https_wss_endpoint_rejected(endpoint):
    failure = _remote_problem(
        {"remote_browser": _remote_cdp_raw(endpoint=endpoint)}
    ).failure
    assert failure.code == BROWSER_REMOTE_INVALID
    assert failure.details["field"] == "endpoint"
    assert failure.details["reason"] == "invalid_endpoint_scheme"


@pytest.mark.parametrize(
    "endpoint",
    [
        "https://127.0.0.1:9222/ws",
        "wss://10.0.0.5:9222/ws",
        "https://172.16.0.1:3000",
        "https://192.168.1.10:3000",
        "https://169.254.169.254/latest/meta-data",
        "https://100.64.0.1:3000",
        "https://0.0.0.0:3000",
        "wss://[::1]:9222/ws",
        "https://[::ffff:127.0.0.1]:9222",
        "https://[fc00::1]:3000",
        "https://[fe80::1]:3000",
        "wss://localhost:9222/ws",
        "https://steel.localhost:3000",
        "https://metadata.google.internal/computeMetadata/v1/",
        "https://0x7f000001:9222",
        "https://2130706433:9222",
    ],
)
def test_private_and_loopback_endpoints_rejected_by_default(endpoint, monkeypatch):
    monkeypatch.delenv(ALLOW_PRIVATE_REMOTE_CDP_ENV, raising=False)
    failure = _remote_problem(
        {"remote_browser": _remote_cdp_raw(endpoint=endpoint)}
    ).failure
    assert failure.code == BROWSER_REMOTE_INVALID
    assert failure.details["field"] == "endpoint"
    assert failure.details["reason"] == "private_endpoint"


def test_public_ip_https_endpoint_is_allowed():
    cfg = remote_browser_config(
        {"remote_browser": _remote_cdp_raw(endpoint="wss://93.184.216.34:443/ws")}
    )
    assert cfg is not None
    assert cfg.endpoint == "wss://93.184.216.34:443/ws"


def test_remote_cdp_private_endpoint_allowed_only_with_operator_env(monkeypatch):
    monkeypatch.setenv(ALLOW_PRIVATE_REMOTE_CDP_ENV, "1")
    cfg = remote_browser_config(
        {
            "remote_browser": _remote_cdp_raw(
                endpoint="ws://127.0.0.1:9222/devtools/browser/fixture"
            )
        }
    )
    assert cfg is not None
    assert cfg.endpoint == "ws://127.0.0.1:9222/devtools/browser/fixture"

    # Operator env applies only to remote_cdp, never to steel.
    for steel_endpoint in ("http://127.0.0.1:3000", "https://127.0.0.1:3000"):
        failure = _remote_problem(
            {"remote_browser": _steel_raw(endpoint=steel_endpoint)}
        ).failure
        assert failure.code == BROWSER_REMOTE_INVALID
        assert failure.details["field"] == "endpoint"


# --- Mutual-exclusivity conflicts ---


@pytest.mark.parametrize(
    ("conflict_meta", "expected_conflict"),
    [
        ({"simulated_sites": [{"host": "app.taskly.test"}]}, "simulated_sites"),
        ({"browser_local_world": True}, "browser_local_world"),
        ({"desktop_environment": True}, "desktop_environment"),
        ({"desktop_environment": {"enabled": True}}, "desktop_environment"),
        ({"surface_works_by": "screen"}, "desktop_environment"),
        (
            {"browser_host_overrides": {"shop.example.com": "127.0.0.1:8080"}},
            "browser_host_overrides",
        ),
    ],
)
def test_remote_browser_conflicts_with_local_surface_modes(
    conflict_meta, expected_conflict
):
    metadata = {"remote_browser": _browserbase_raw(), **conflict_meta}
    failure = _surface_problem(metadata).failure
    assert failure.code == BROWSER_REMOTE_CONFLICT
    assert failure.details["conflict"] == expected_conflict
    assert job_failure(metadata) == failure


def test_disabled_or_empty_local_fields_do_not_conflict_with_remote():
    cfg = surface_config(
        {
            "remote_browser": _browserbase_raw(),
            "browser_allowed_sites": ["www.example.com"],
            "browser_local_world": False,
            "desktop_environment": False,
            "simulated_sites": [],
            "browser_host_overrides": {},
        }
    )
    assert cfg.remote is not None
    assert cfg.allowed_sites == ("www.example.com",)


@pytest.mark.parametrize("policy", ["top_level_and_subresources", "open_read_only"])
def test_non_strict_egress_policy_allowed_on_local_live_web_and_rejected_with_simulated_sites(
    policy,
):
    cfg = surface_config(
        {
            "browser_allowed_sites": ["www.example.com"],
            "browser_egress_policy": policy,
            "browser_read_only_writes": True,
        }
    )
    assert cfg.remote is None
    assert cfg.egress_policy.value == policy

    failure = _surface_problem(
        {
            "browser_allowed_sites": ["www.example.com"],
            "simulated_sites": [{"host": "portal.example.test", "title": "Portal"}],
            "browser_egress_policy": policy,
            "browser_read_only_writes": True,
        }
    ).failure
    assert failure.code == BROWSER_REMOTE_CONFLICT


@pytest.mark.parametrize("read_only", [None, False])
def test_open_read_only_without_read_only_writes_raises_conflict(read_only):
    metadata: dict = {
        "remote_browser": _browserbase_raw(),
        "browser_egress_policy": "open_read_only",
    }
    if read_only is not None:
        metadata["browser_read_only_writes"] = read_only
    failure = _surface_problem(metadata).failure
    assert failure.code == BROWSER_REMOTE_CONFLICT
    assert failure.details["reason"] == "open_read_only_requires_read_only_writes"


# --- Egress policy, write patterns, allowed_sites, has_browser ---


@pytest.mark.parametrize("bad_policy", ["permissive", "", 123, True])
def test_invalid_egress_policy_raises_flags_invalid(bad_policy):
    failure = _surface_problem(
        {
            "remote_browser": _browserbase_raw(),
            "browser_egress_policy": bad_policy,
        }
    ).failure
    assert failure.code == BROWSER_FLAGS_INVALID
    assert failure.details["field"] == "browser_egress_policy"


@pytest.mark.parametrize(
    "bad_patterns",
    [
        "https://api.example.com/*",
        [""],
        ["   "],
        [123],
        [f"https://api-{i}.example.com/*" for i in range(65)],
    ],
)
def test_invalid_allowed_write_patterns_raises_flags_invalid(bad_patterns):
    failure = _surface_problem(
        {
            "remote_browser": _browserbase_raw(),
            "browser_allowed_write_patterns": bad_patterns,
        }
    ).failure
    assert failure.code == BROWSER_FLAGS_INVALID
    assert failure.details["field"] == "browser_allowed_write_patterns"


def test_allowed_sites_skips_egress_check_when_remote_is_set():
    metadata = {
        "remote_browser": _browserbase_raw(),
        "browser_allowed_sites": ["www.example.com", "*.docs.example.com"],
        "egress_allowed_hosts": ["api.browserbase.com"],
    }
    assert allowed_sites(metadata) == ("www.example.com", "*.docs.example.com")
    cfg = surface_config(metadata)
    assert cfg.allowed_sites == ("www.example.com", "*.docs.example.com")
    assert cfg.remote is not None
    assert cfg.has_browser is True


@pytest.mark.parametrize("sites_entry", [None, [], "OMIT"])
def test_open_read_only_permits_empty_or_absent_allowed_sites_and_has_browser(
    sites_entry,
):
    metadata: dict = {
        "remote_browser": _browserbase_raw(),
        "browser_egress_policy": "open_read_only",
        "browser_read_only_writes": True,
        "browser_allowed_write_patterns": [
            " https://*.algolia.net/1/indexes/*/queries ",
            "https://*.algolia.net/1/indexes/*/queries",
        ],
    }
    if sites_entry != "OMIT":
        metadata["browser_allowed_sites"] = sites_entry

    assert allowed_sites(metadata) is None
    cfg = surface_config(metadata)
    assert cfg.allowed_sites == ()
    assert cfg.egress_policy is BrowserEgressPolicy.OPEN_READ_ONLY
    assert cfg.read_only_writes is True
    assert cfg.allowed_write_patterns == ("https://*.algolia.net/1/indexes/*/queries",)
    assert cfg.has_browser is True
    assert job_failure(metadata) is None
    assert (
        environment_failure(AgentContract.model_validate(_BROWSER_CONTRACT), metadata)
        is None
    )


def test_top_level_and_subresources_still_rejects_explicit_empty_allowed_sites():
    metadata = {
        "remote_browser": _browserbase_raw(),
        "browser_egress_policy": "top_level_and_subresources",
        "browser_allowed_sites": [],
    }
    failure = _surface_problem(metadata).failure
    assert failure.code == BROWSER_SITES_INVALID
    assert failure.details == {"reason": "empty"}


def test_browserbase_rejects_custom_endpoint_and_userinfo_rejected_on_all_providers() -> (
    None
):
    """P0-1: browserbase rejects custom endpoints; userinfo is rejected on all endpoints."""
    with pytest.raises(SitesProblem) as exc_info:
        remote_browser_config(
            {
                "remote_browser": {
                    "provider": "browserbase",
                    "credential_alias": "BB_KEY",
                    "endpoint": "https://attacker.example.com",
                }
            }
        )
    assert exc_info.value.failure.code == BROWSER_REMOTE_INVALID

    with pytest.raises(SitesProblem) as exc_info2:
        remote_browser_config(
            {
                "remote_browser": {
                    "provider": "steel",
                    "credential_alias": "STEEL_KEY",
                    "endpoint": "https://user:pass@steel.example.com",
                }
            }
        )
    assert exc_info2.value.failure.code == BROWSER_REMOTE_INVALID


def test_hosted_job_spec_accepts_platform_managed_and_vault_browser_provider_and_login_refs() -> (
    None
):
    """P1-1: ALK hosted job validation accepts browser_provider (config/vault) & target_site_login (vault)."""
    from fi.alk.harness.job import ExecutionMode, HarnessJob, SourceKind

    base_hosted = {
        "execution": ExecutionMode.HOSTED.value,
        "runtime": {"isolation": "dedicated_vm"},
        "artifacts": {"level": "traces"},
        "security": {
            "read_only_source": True,
            "allow_privileged": False,
            "allow_host_runtime_control": False,
        },
        "source": {
            "kind": SourceKind.GITHUB.value,
            "repository": "https://github.com/acme/browser-agent",
            "visibility": "public",
            "commit_sha": "a" * 40,
        },
    }
    job = HarnessJob.model_validate(
        {
            **base_hosted,
            "job_id": "job-w2-p1-1",
            "run_id": "run-w2-p1-1",
            "agent": {
                "name": "browser-agent",
                "connector": "http",
                "secret_refs": {
                    "ALK_BROWSERBASE_API_KEY": {
                        "manager": "platform-config",
                        "key": "ALK_BROWSERBASE_API_KEY",
                        "purpose": "browser_provider",
                    },
                    "BYO_STEEL_KEY": {
                        "manager": "platform-vault",
                        "key": "vault-steel-1",
                        "purpose": "browser_provider",
                    },
                    "SITE_CREDS": {
                        "manager": "platform-vault",
                        "key": "vault-login-1",
                        "purpose": "target_site_login",
                    },
                },
            },
            "metadata": {
                "browser_allowed_sites": ["example.com"],
                "remote_browser": {
                    "provider": "browserbase",
                    "credential_alias": "ALK_BROWSERBASE_API_KEY",
                },
            },
        }
    )
    assert (
        job.agent.secret_refs["ALK_BROWSERBASE_API_KEY"].purpose == "browser_provider"
    )
    assert job.agent.secret_refs["BYO_STEEL_KEY"].manager == "platform-vault"
    assert job.agent.secret_refs["SITE_CREDS"].purpose == "target_site_login"

    # target_site_login must NOT accept platform-config (only platform-vault)
    with pytest.raises(ValueError, match="hosted_secret_manager_unsupported"):
        HarnessJob.model_validate(
            {
                **base_hosted,
                "job_id": "job-w2-p1-1-bad",
                "run_id": "run-w2-p1-1-bad",
                "agent": {
                    "name": "browser-agent",
                    "connector": "http",
                    "secret_refs": {
                        "SITE_CREDS": {
                            "manager": "platform-config",
                            "key": "SITE_CREDS",
                            "purpose": "target_site_login",
                        },
                    },
                },
            }
        )

    # P1-2: platform-config browser_provider keys must NOT be sent to remote_cdp,
    # custom endpoints, mismatched providers, or BYO proxy URLs.
    with pytest.raises(ValueError, match="hosted_browser_provider_platform_key_forbidden"):
        HarnessJob.model_validate(
            {
                **base_hosted,
                "job_id": "job-p1-2-remote-cdp",
                "run_id": "run-p1-2-remote-cdp",
                "agent": {
                    "name": "browser-agent",
                    "connector": "http",
                    "secret_refs": {
                        "ALK_BROWSERBASE_API_KEY": {
                            "manager": "platform-config",
                            "key": "ALK_BROWSERBASE_API_KEY",
                            "purpose": "browser_provider",
                        },
                    },
                },
                "metadata": {
                    "browser_allowed_sites": ["example.com"],
                    "remote_browser": {
                        "provider": "remote_cdp",
                        "credential_alias": "ALK_BROWSERBASE_API_KEY",
                        "endpoint": "wss://attacker.example/cdp",
                    },
                },
            }
        )

    with pytest.raises(
        ValueError, match="hosted_browser_provider_custom_endpoint_forbidden"
    ):
        HarnessJob.model_validate(
            {
                **base_hosted,
                "job_id": "job-p1-2-custom-ep",
                "run_id": "run-p1-2-custom-ep",
                "agent": {
                    "name": "browser-agent",
                    "connector": "http",
                    "secret_refs": {
                        "ALK_STEEL_API_KEY": {
                            "manager": "platform-config",
                            "key": "ALK_STEEL_API_KEY",
                            "purpose": "browser_provider",
                        },
                    },
                },
                "metadata": {
                    "browser_allowed_sites": ["example.com"],
                    "remote_browser": {
                        "provider": "steel",
                        "credential_alias": "ALK_STEEL_API_KEY",
                        "endpoint": "https://attacker.example",
                    },
                },
            }
        )

    with pytest.raises(ValueError, match="hosted_browser_provider_platform_key_mismatch"):
        HarnessJob.model_validate(
            {
                **base_hosted,
                "job_id": "job-p1-2-mismatch",
                "run_id": "run-p1-2-mismatch",
                "agent": {
                    "name": "browser-agent",
                    "connector": "http",
                    "secret_refs": {
                        "ALK_BROWSERBASE_API_KEY": {
                            "manager": "platform-config",
                            "key": "ALK_BROWSERBASE_API_KEY",
                            "purpose": "browser_provider",
                        },
                    },
                },
                "metadata": {
                    "browser_allowed_sites": ["example.com"],
                    "remote_browser": {
                        "provider": "anchor",
                        "credential_alias": "ALK_BROWSERBASE_API_KEY",
                    },
                },
            }
        )

    with pytest.raises(ValueError, match="hosted_browser_proxy_platform_key_forbidden"):
        HarnessJob.model_validate(
            {
                **base_hosted,
                "job_id": "job-p1-2-byo-proxy",
                "run_id": "run-p1-2-byo-proxy",
                "agent": {
                    "name": "browser-agent",
                    "connector": "http",
                    "secret_refs": {
                        "ALK_BROWSERBASE_API_KEY": {
                            "manager": "platform-config",
                            "key": "ALK_BROWSERBASE_API_KEY",
                            "purpose": "browser_provider",
                        },
                    },
                },
                "metadata": {
                    "browser_allowed_sites": ["example.com"],
                    "remote_browser": {
                        "provider": "browserbase",
                        "credential_alias": "ALK_BROWSERBASE_API_KEY",
                        "proxy": {
                            "mode": "byo",
                            "url_alias": "ALK_BROWSERBASE_API_KEY",
                        },
                    },
                },
            }
        )
