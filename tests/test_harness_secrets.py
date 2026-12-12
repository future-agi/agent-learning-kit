import pytest

from fi.alk.harness.secrets import (
    SecretResolutionError,
    resolve_worker_secrets,
    runtime_configuration_value,
    target_provider_environment,
    worker_environment,
)
from fi.simulate.runtime.spec import SecretRef


@pytest.mark.parametrize(
    "alias",
    ["VERTEXAI_LOCATION", "VERTEX_LOCATION", "VERTEXAI_PROJECT", "VERTEX_PROJECT"],
)
@pytest.mark.parametrize("explicit", ["", "chosen-value"])
def test_target_provider_projection_preserves_explicit_aliases(alias, explicit):
    values = {
        "GOOGLE_CLOUD_LOCATION": "global",
        "GOOGLE_CLOUD_PROJECT": "target-project",
        alias: explicit,
    }
    projected = target_provider_environment(values)
    assert projected[alias] == explicit
    primary = "VERTEXAI_LOCATION" if "LOCATION" in alias else "VERTEXAI_PROJECT"
    if alias != primary:
        assert primary not in projected
    assert len(values) == 3


def test_target_provider_projection_does_not_read_host_configuration(monkeypatch):
    monkeypatch.setenv("GOOGLE_CLOUD_LOCATION", "host-location")
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "host-project")
    assert target_provider_environment({}) == {}
    assert target_provider_environment({"GOOGLE_CLOUD_LOCATION": ""}) == {
        "GOOGLE_CLOUD_LOCATION": ""
    }


def _ref(manager="futureagi", key="secret-livekit"):
    return SecretRef(manager=manager, key=key, purpose="voice connection")


def test_resolves_reference_to_alias_only_at_worker_boundary():
    resolved = resolve_worker_secrets(
        {"LIVEKIT_API_KEY": _ref()},
        environment={"secret-livekit": "resolved-value"},
    )

    assert resolved == {"LIVEKIT_API_KEY": "resolved-value"}


def test_missing_or_unsupported_secret_reference_fails_closed():
    with pytest.raises(SecretResolutionError, match="unavailable"):
        resolve_worker_secrets({"LIVEKIT_API_KEY": _ref()}, environment={})
    with pytest.raises(SecretResolutionError, match="unsupported"):
        resolve_worker_secrets(
            {"LIVEKIT_API_KEY": _ref(manager="unknown")},
            environment={"secret-livekit": "value"},
        )


def test_worker_does_not_inherit_unrelated_host_secrets():
    child = worker_environment(
        {"LIVEKIT_API_KEY": "job-value"},
        host_environment={
            "PATH": "/bin",
            "AWS_SECRET_ACCESS_KEY": "host-secret",
            "UNRELATED_CUSTOMER_TOKEN": "other-secret",
        },
    )

    assert child == {"PATH": "/bin", "LIVEKIT_API_KEY": "job-value"}


def test_uploaded_runtime_values_cannot_replace_runner_model_credentials():
    child = worker_environment(
        {},
        runtime_configuration={
            "GOOGLE_APPLICATION_CREDENTIALS": "customer.json",
            "OPENAI_API_KEY": "customer-openai",
        },
        host_environment={
            "PATH": "/bin",
            "GOOGLE_APPLICATION_CREDENTIALS": "/runner/google.json",
            "GOOGLE_CLOUD_PROJECT": "runner-project",
        },
    )

    assert child["GOOGLE_APPLICATION_CREDENTIALS"] == "/runner/google.json"
    assert child["GOOGLE_CLOUD_PROJECT"] == "runner-project"
    assert "OPENAI_API_KEY" not in child
    assert (
        runtime_configuration_value("GOOGLE_APPLICATION_CREDENTIALS", environment=child)
        == "customer.json"
    )
    assert (
        runtime_configuration_value("OPENAI_API_KEY", environment=child)
        == "customer-openai"
    )


def test_google_adk_approval_reaches_harness_worker_but_cannot_be_uploaded():
    child = worker_environment(
        {"ALK_GOOGLE_ADK_EXPLICITLY_APPROVED_BY_USER": "customer-value"},
        host_environment={"ALK_GOOGLE_ADK_EXPLICITLY_APPROVED_BY_USER": "1"},
    )

    assert child["ALK_GOOGLE_ADK_EXPLICITLY_APPROVED_BY_USER"] == "1"


def test_worker_inherits_runner_topology_but_uploaded_values_cannot_replace_it():
    child = worker_environment(
        {
            "ALK_DOCKER_NETWORK": "customer-network",
            "ALK_RUNNER_CONTAINER": "customer-container",
            "HARNESS_WEBHOOK_HOST": "127.0.0.1",
            "HARNESS_RUNTIME_WEBHOOK_URL": "http://customer.invalid",
        },
        host_environment={
            "ALK_DOCKER_NETWORK": "runner-network",
            "ALK_RUNNER_CONTAINER": "self",
            "ALK_DOCKER_PUBLISHED_HOST": "host.docker.internal",
            "HARNESS_WEBHOOK_HOST": "0.0.0.0",
            "HARNESS_RUNTIME_WEBHOOK_URL": "http://runner.internal:8787",
        },
    )

    assert child["ALK_DOCKER_NETWORK"] == "runner-network"
    assert child["ALK_RUNNER_CONTAINER"] == "self"
    assert child["ALK_DOCKER_PUBLISHED_HOST"] == "host.docker.internal"
    assert child["HARNESS_WEBHOOK_HOST"] == "0.0.0.0"
    assert child["HARNESS_RUNTIME_WEBHOOK_URL"] == "http://runner.internal:8787"


def test_worker_inherits_only_the_runners_cartesia_voice_credential():
    child = worker_environment(
        {"LIVEKIT_API_KEY": "job-livekit", "CARTESIA_API_KEY": "job-cartesia"},
        host_environment={
            "PATH": "/bin",
            "LIVEKIT_API_KEY": "runner-livekit",
            "LIVEKIT_API_SECRET": "runner-secret",
            "DEEPGRAM_API_KEY": "runner-deepgram",
            "CARTESIA_API_KEY": "runner-cartesia",
        },
    )

    assert child["LIVEKIT_API_KEY"] == "job-livekit"
    assert "LIVEKIT_API_SECRET" not in child
    assert "DEEPGRAM_API_KEY" not in child
    # The one exception: the runner's Cartesia key voices the simulated caller
    # (call_runner.py, `cartesia_key`), so the worker inherits it (f0b3fcea, #69), and a job's
    # own value can't replace it.
    assert child["CARTESIA_API_KEY"] == "runner-cartesia"

    # A job that sends no LiveKit key gets none: the runner's key isn't inherited either.
    without_job_keys = worker_environment(
        {},
        host_environment={"PATH": "/bin", "LIVEKIT_API_KEY": "runner-livekit"},
    )
    assert "LIVEKIT_API_KEY" not in without_job_keys


def test_worker_inherits_runner_model_roles_but_jobs_cannot_replace_them():
    child = worker_environment(
        {
            "ALK_AGENT_MODEL": "customer-agent",
            "ALK_USER_MODEL": "customer-user",
            "ALK_JUDGE_MODEL": "customer-judge",
        },
        host_environment={
            "ALK_AGENT_MODEL": "runner-agent",
            "ALK_USER_MODEL": "runner-user",
            "ALK_JUDGE_MODEL": "runner-judge",
        },
    )

    assert child["ALK_AGENT_MODEL"] == "runner-agent"
    assert child["ALK_USER_MODEL"] == "runner-user"
    assert child["ALK_JUDGE_MODEL"] == "runner-judge"


def test_runner_reserved_environment_allows_customer_fi_vars_and_blocks_harness_observability():
    from fi.alk.harness import secrets

    for allowed in ("FI_API_KEY", "FI_SECRET_KEY", "FI_BASE_URL"):
        assert allowed not in secrets.RUNNER_RESERVED_ENVIRONMENT
        assert not secrets.runner_name_reserved(allowed)
        assert not secrets.runner_name_reserved(allowed.lower())

    for blocked in (
        "HARNESS_OBSERVABILITY",
        "HARNESS_OBSERVABILITY_API_KEY",
        "HARNESS_OBSERVABILITY_SECRET_KEY",
        "HARNESS_OBSERVABILITY_URL",
        "HARNESS_OBSERVABILITY_PROJECT",
        "HARNESS_PLATFORM_URL",
        "HARNESS_PLATFORM_API_KEY",
        "HARNESS_PLATFORM_SECRET_KEY",
        "HARNESS_PLATFORM_WORKSPACE_ID",
        "HARNESS_WEBHOOK_HOST",
        "HARNESS_WEBHOOK_PORT",
        "ALK_SANDBOX_TOKEN",
    ):
        assert secrets.runner_name_reserved(blocked)
        assert secrets.runner_name_reserved(f"  {blocked.lower()}  ")


def test_worker_inherits_harness_observability_not_host_fi_keys():
    from fi.alk.harness import secrets

    child = worker_environment(
        {
            "HARNESS_OBSERVABILITY_API_KEY": "customer-obs-override",
            "HARNESS_OBSERVABILITY_SECRET_KEY": "customer-obs-secret-override",
            "HARNESS_OBSERVABILITY_URL": "https://customer-obs.invalid",
            "HARNESS_OBSERVABILITY_PROJECT": "customer-proj-override",
            "HARNESS_PLATFORM_WORKSPACE_ID": "customer-ws-override",
            "FI_API_KEY": "customer-fi-direct-attempt",
        },
        runtime_configuration={
            "FI_API_KEY": "customer-fi-key",
            "FI_SECRET_KEY": "customer-fi-secret",
            "FI_BASE_URL": "https://customer-fi.example",
        },
        host_environment={
            "PATH": "/bin",
            "FI_API_KEY": "host-fi-key",
            "FI_SECRET_KEY": "host-fi-secret",
            "FI_BASE_URL": "https://host-fi.invalid",
            "HARNESS_OBSERVABILITY": "on",
            "HARNESS_OBSERVABILITY_API_KEY": "platform-obs-key",
            "HARNESS_OBSERVABILITY_SECRET_KEY": "platform-obs-secret",
            "HARNESS_OBSERVABILITY_URL": "https://platform-obs.example",
            "HARNESS_OBSERVABILITY_PROJECT": "hosted-harness",
            "HARNESS_PLATFORM_WORKSPACE_ID": "ws-platform-1",
        },
    )

    assert "FI_API_KEY" not in child
    assert "FI_SECRET_KEY" not in child
    assert "FI_BASE_URL" not in child
    assert child["HARNESS_OBSERVABILITY"] == "on"
    assert child["HARNESS_OBSERVABILITY_API_KEY"] == "platform-obs-key"
    assert child["HARNESS_OBSERVABILITY_SECRET_KEY"] == "platform-obs-secret"
    assert child["HARNESS_OBSERVABILITY_URL"] == "https://platform-obs.example"
    assert child["HARNESS_OBSERVABILITY_PROJECT"] == "hosted-harness"
    assert child["HARNESS_PLATFORM_WORKSPACE_ID"] == "ws-platform-1"
    assert child["ALK_RUNTIME_VALUE_FI_API_KEY"] == "customer-fi-key"
    assert child["ALK_RUNTIME_VALUE_FI_SECRET_KEY"] == "customer-fi-secret"
    assert child["ALK_RUNTIME_VALUE_FI_BASE_URL"] == "https://customer-fi.example"
    assert secrets.is_hosted_or_sandbox_process({"ALK_HOSTED_EXECUTION": "1"})
    assert secrets.is_hosted_or_sandbox_process({"ALK_RUNTIME_CONFIGURATION_NAMES": ""})
    assert not secrets.is_hosted_or_sandbox_process({"PATH": "/bin"})
