"""Authoring credentials must not change the target/simulator's gateway identity."""

from fi import agentcc
from fi.alk.harness.config import provider_env


def test_authoring_key_is_separate_from_simulator_key(monkeypatch):
    monkeypatch.setenv("AGENTCC_API_KEY", "simulator-key")
    monkeypatch.setenv("ALK_AUTHORING_GATEWAY_API_KEY", "authoring-key")
    monkeypatch.setenv("AGENTCC_BASE_URL", "https://gateway.example.test/")
    monkeypatch.delenv("ALK_CLAUDE_GATEWAY_URL", raising=False)
    monkeypatch.delenv("ALK_CLAUDE_GATEWAY_API_KEY", raising=False)
    assert agentcc.gateway().api_key == "simulator-key"
    assert agentcc.authoring_gateway().api_key == "authoring-key"
    assert (
        provider_env("vertex_ai/gemini-3.7-flash")["ANTHROPIC_AUTH_TOKEN"]
        == "authoring-key"
    )


def test_local_authoring_keeps_existing_gateway(monkeypatch):
    monkeypatch.delenv("ALK_AUTHORING_GATEWAY_API_KEY", raising=False)
    monkeypatch.setenv("AGENTCC_API_KEY", "local-key")
    assert agentcc.authoring_gateway() == agentcc.gateway()
    monkeypatch.delenv("AGENTCC_API_KEY")
    assert agentcc.authoring_gateway() is None


def test_adk_authoring_uses_scoped_key(monkeypatch):
    from google.adk.models import Gemini

    from fi.alk.harness.backends.vertex_gemini import _llm

    monkeypatch.setenv("AGENTCC_API_KEY", "simulator-key")
    monkeypatch.setenv("ALK_AUTHORING_GATEWAY_API_KEY", "authoring-key")
    llm = _llm("gemini-3.7-flash")
    assert isinstance(llm, Gemini)
    assert llm.client_kwargs["api_key"] == "authoring-key"
    assert agentcc.gateway().api_key == "simulator-key"


def test_hosted_secret_loader_preserves_authoring_key(tmp_path):
    import json

    from fi.alk.harness.hosted_entrypoint import load_simulator_secret_values

    path = tmp_path / "simulator-secrets.json"
    path.write_text(
        json.dumps(
            {
                "ALK_AUTHORING_GATEWAY_API_KEY": "scoped-key",
                "AGENTCC_API_KEY": "simulator-key",
            }
        )
    )
    values = load_simulator_secret_values(path)
    assert values["ALK_AUTHORING_GATEWAY_API_KEY"] == "scoped-key"
    assert values["AGENTCC_API_KEY"] == "simulator-key"
