"""Validation tests for hosted platform-config browser_provider credential aliases."""

from __future__ import annotations

import pytest

from fi.alk.harness.job import HarnessJob


def _base_hosted_job() -> dict:
    return {
        "schema_version": "futureagi.harness-job.v1",
        "job_id": "job-browser-alias-1",
        "run_id": "run-browser-alias-1",
        "execution": "hosted",
        "source": {
            "kind": "github",
            "repository": "https://github.com/example/agent",
            "visibility": "public",
            "commit_sha": "a" * 40,
        },
        "runtime": {
            "isolation": "dedicated_vm",
            "parallelism": 1,
            "cpu_units": 2,
        },
        "scenario_count": 1,
        "artifacts": {"level": "metadata-only"},
    }


@pytest.mark.parametrize(
    ("provider", "alias"),
    [
        ("browserbase", "MY_BROWSERBASE_CRED"),
        ("steel", "TEAM_STEEL_KEY_01"),
        ("anchor", "ANCHOR_PROD_TOKEN"),
    ],
)
def test_platform_config_accepts_declared_non_canonical_credential_alias(
    provider: str, alias: str
) -> None:
    job = HarnessJob.model_validate(
        {
            **_base_hosted_job(),
            "agent": {
                "name": "browser-agent",
                "connector": "http",
                "secret_refs": {
                    alias: {
                        "manager": "platform-config",
                        "key": alias,
                        "purpose": "browser_provider",
                    }
                },
            },
            "metadata": {
                "browser_allowed_sites": ["example.com"],
                "remote_browser": {
                    "provider": provider,
                    "credential_alias": alias,
                },
            },
        }
    )
    assert job.agent.secret_refs[alias].manager == "platform-config"
    assert job.agent.secret_refs[alias].key == alias
    assert job.agent.secret_refs[alias].purpose == "browser_provider"


def test_platform_config_still_accepts_canonical_provider_key() -> None:
    job = HarnessJob.model_validate(
        {
            **_base_hosted_job(),
            "agent": {
                "name": "browser-agent",
                "connector": "http",
                "secret_refs": {
                    "BROWSERBASE_API_KEY": {
                        "manager": "platform-config",
                        "key": "BROWSERBASE_API_KEY",
                        "purpose": "browser_provider",
                    }
                },
            },
            "metadata": {
                "browser_allowed_sites": ["example.com"],
                "remote_browser": {
                    "provider": "browserbase",
                    "credential_alias": "BROWSERBASE_API_KEY",
                },
            },
        }
    )
    assert job.agent.secret_refs["BROWSERBASE_API_KEY"].key == "BROWSERBASE_API_KEY"


def test_platform_config_rejects_mismatched_key_for_declared_alias() -> None:
    with pytest.raises(
        ValueError, match="hosted_browser_provider_platform_key_mismatch"
    ):
        HarnessJob.model_validate(
            {
                **_base_hosted_job(),
                "agent": {
                    "name": "browser-agent",
                    "connector": "http",
                    "secret_refs": {
                        "MY_STEEL_CRED": {
                            "manager": "platform-config",
                            "key": "DIFFERENT_KEY",
                            "purpose": "browser_provider",
                        }
                    },
                },
                "metadata": {
                    "browser_allowed_sites": ["example.com"],
                    "remote_browser": {
                        "provider": "steel",
                        "credential_alias": "MY_STEEL_CRED",
                    },
                },
            }
        )


def test_platform_config_rejects_undeclared_non_canonical_browser_provider_ref() -> (
    None
):
    with pytest.raises(
        ValueError, match="hosted_browser_provider_platform_key_mismatch"
    ):
        HarnessJob.model_validate(
            {
                **_base_hosted_job(),
                "agent": {
                    "name": "browser-agent",
                    "connector": "http",
                    "secret_refs": {
                        "MY_STEEL_CRED": {
                            "manager": "platform-config",
                            "key": "MY_STEEL_CRED",
                            "purpose": "browser_provider",
                        },
                        "UNDECLARED_EXTRA_KEY": {
                            "manager": "platform-config",
                            "key": "UNDECLARED_EXTRA_KEY",
                            "purpose": "browser_provider",
                        },
                    },
                },
                "metadata": {
                    "browser_allowed_sites": ["example.com"],
                    "remote_browser": {
                        "provider": "steel",
                        "credential_alias": "MY_STEEL_CRED",
                    },
                },
            }
        )


@pytest.mark.parametrize("bad_alias", ["BAD-ALIAS", "123_STARTS_DIGIT", "BAD ALIAS"])
def test_platform_config_rejects_invalid_env_identifier_alias(bad_alias: str) -> None:
    with pytest.raises(
        ValueError, match="hosted_browser_provider_platform_key_mismatch"
    ):
        HarnessJob.model_validate(
            {
                **_base_hosted_job(),
                "agent": {
                    "name": "browser-agent",
                    "connector": "http",
                    "secret_refs": {
                        bad_alias: {
                            "manager": "platform-config",
                            "key": bad_alias,
                            "purpose": "browser_provider",
                        }
                    },
                },
                "metadata": {
                    "browser_allowed_sites": ["example.com"],
                    "remote_browser": {
                        "provider": "steel",
                        "credential_alias": bad_alias,
                    },
                },
            }
        )


def test_platform_config_still_rejects_cross_provider_canonical_key() -> None:
    with pytest.raises(
        ValueError, match="hosted_browser_provider_platform_key_mismatch"
    ):
        HarnessJob.model_validate(
            {
                **_base_hosted_job(),
                "agent": {
                    "name": "browser-agent",
                    "connector": "http",
                    "secret_refs": {
                        "ALK_BROWSERBASE_API_KEY": {
                            "manager": "platform-config",
                            "key": "ALK_BROWSERBASE_API_KEY",
                            "purpose": "browser_provider",
                        }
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


def test_platform_config_alias_blocks_cdp_and_custom_endpoint() -> None:
    with pytest.raises(
        ValueError, match="hosted_browser_provider_platform_key_forbidden"
    ):
        HarnessJob.model_validate(
            {
                **_base_hosted_job(),
                "agent": {
                    "name": "browser-agent",
                    "connector": "http",
                    "secret_refs": {
                        "MY_CDP_KEY": {
                            "manager": "platform-config",
                            "key": "MY_CDP_KEY",
                            "purpose": "browser_provider",
                        }
                    },
                },
                "metadata": {
                    "browser_allowed_sites": ["example.com"],
                    "remote_browser": {
                        "provider": "remote_cdp",
                        "credential_alias": "MY_CDP_KEY",
                        "endpoint": "wss://browser.example/cdp",
                    },
                },
            }
        )

    with pytest.raises(
        ValueError, match="hosted_browser_provider_custom_endpoint_forbidden"
    ):
        HarnessJob.model_validate(
            {
                **_base_hosted_job(),
                "agent": {
                    "name": "browser-agent",
                    "connector": "http",
                    "secret_refs": {
                        "MY_STEEL_KEY": {
                            "manager": "platform-config",
                            "key": "MY_STEEL_KEY",
                            "purpose": "browser_provider",
                        }
                    },
                },
                "metadata": {
                    "browser_allowed_sites": ["example.com"],
                    "remote_browser": {
                        "provider": "steel",
                        "credential_alias": "MY_STEEL_KEY",
                        "endpoint": "https://custom.example",
                    },
                },
            }
        )
