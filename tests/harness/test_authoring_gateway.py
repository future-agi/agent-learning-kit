"""The scoped authoring key is used where a process authors, and nowhere else.

The platform meters hosted authoring from the gateway's record of one execution-scoped key
(``ALK_AUTHORING_GATEWAY_API_KEY``). A process authors when it keeps an authoring spend
ledger, the calls the platform billed as authoring before. The run phase keeps none: its
simulated customer and judge are billed as text usage and must stay on the simulator key.
"""

import json

import pytest

from fi import agentcc
from fi.alk.harness import spend
from fi.alk.harness.config import provider_env

SIMULATOR_KEY = "simulator-key"
AUTHORING_KEY = "authoring-key"


@pytest.fixture(autouse=True)
def no_ledger(monkeypatch):
    """Start every test as a process that keeps no authoring ledger."""
    monkeypatch.setattr(agentcc, "_keeps_authoring_ledger", False)
    monkeypatch.setattr(spend, "_path", None)
    monkeypatch.delenv("ALK_SPEND_JOURNAL", raising=False)


@pytest.fixture
def both_keys(monkeypatch):
    """A hosted sandbox's environment: the simulator key and the scoped authoring key."""
    monkeypatch.setenv("AGENTCC_API_KEY", SIMULATOR_KEY)
    monkeypatch.setenv("AGENTCC_BASE_URL", "https://gateway.example.test/")
    monkeypatch.setenv("ALK_CLAUDE_GATEWAY_URL", "https://gateway.example.test/anthropic")
    monkeypatch.setenv("ALK_CLAUDE_GATEWAY_API_KEY", SIMULATOR_KEY)
    monkeypatch.setenv("ALK_AUTHORING_GATEWAY_API_KEY", AUTHORING_KEY)
    monkeypatch.setenv("ALK_HARNESS_MODEL", "vertex_ai/gemini-3.7-flash")


def test_authoring_key_is_separate_from_simulator_key(monkeypatch, tmp_path):
    monkeypatch.setenv("AGENTCC_API_KEY", SIMULATOR_KEY)
    monkeypatch.setenv("ALK_AUTHORING_GATEWAY_API_KEY", AUTHORING_KEY)
    monkeypatch.setenv("AGENTCC_BASE_URL", "https://gateway.example.test/")
    monkeypatch.delenv("ALK_CLAUDE_GATEWAY_URL", raising=False)
    monkeypatch.delenv("ALK_CLAUDE_GATEWAY_API_KEY", raising=False)
    spend.journal_to(tmp_path / "cost.json")
    assert agentcc.gateway().api_key == SIMULATOR_KEY
    assert agentcc.authoring_gateway().api_key == AUTHORING_KEY
    assert (
        provider_env("vertex_ai/gemini-3.7-flash")["ANTHROPIC_AUTH_TOKEN"]
        == AUTHORING_KEY
    )


def test_local_authoring_keeps_existing_gateway(monkeypatch, tmp_path):
    spend.journal_to(tmp_path / "cost.json")
    monkeypatch.delenv("ALK_AUTHORING_GATEWAY_API_KEY", raising=False)
    monkeypatch.setenv("AGENTCC_API_KEY", "local-key")
    assert agentcc.authoring_gateway() == agentcc.gateway()
    monkeypatch.delenv("AGENTCC_API_KEY")
    assert agentcc.authoring_gateway() is None


@pytest.mark.parametrize("ledger", ["journal_to", "env"])
def test_a_process_with_an_authoring_ledger_authors_on_the_scoped_key(
    both_keys, monkeypatch, tmp_path, ledger
):
    """The build, adaptation and design journal_to a ledger; the builder chat names it in env."""
    if ledger == "journal_to":
        spend.journal_to(tmp_path / "cost.json")
    else:
        monkeypatch.setenv("ALK_SPEND_JOURNAL", str(tmp_path / "builder-cost.json"))
    env = provider_env("vertex_ai/gemini-3.7-flash")
    assert env["ANTHROPIC_AUTH_TOKEN"] == AUTHORING_KEY
    assert env["ANTHROPIC_BASE_URL"] == "https://gateway.example.test/anthropic"
    assert agentcc.authoring_gateway().api_key == AUTHORING_KEY
    # A ledger switched off again stops authoring on the key.
    if ledger == "journal_to":
        spend.journal_to(None)
        assert provider_env()["ANTHROPIC_AUTH_TOKEN"] == SIMULATOR_KEY


def test_adk_authoring_uses_scoped_key(monkeypatch, tmp_path):
    from google.adk.models import Gemini

    from fi.alk.harness.backends.vertex_gemini import _llm

    monkeypatch.setenv("AGENTCC_API_KEY", SIMULATOR_KEY)
    monkeypatch.setenv("ALK_AUTHORING_GATEWAY_API_KEY", AUTHORING_KEY)
    spend.journal_to(tmp_path / "cost.json")
    llm = _llm("gemini-3.7-flash")
    assert isinstance(llm, Gemini)
    assert llm.client_kwargs["api_key"] == AUTHORING_KEY
    assert agentcc.gateway().api_key == SIMULATOR_KEY


def _run_phase_starts(monkeypatch):
    """What hosted_entrypoint.main does first, without running a job."""
    from fi.alk.harness import hosted_entrypoint

    monkeypatch.setattr(hosted_entrypoint, "publish_source_root", lambda _: None, raising=False)
    monkeypatch.setattr(
        hosted_entrypoint,
        "establish_isolation",
        lambda: (_ for _ in ()).throw(hosted_entrypoint.IsolationUnavailable("stop here")),
    )
    assert hosted_entrypoint.main(["/work/job.json", "--source", "/s", "--output", "/o"]) == (
        hosted_entrypoint.EXIT_CRASHED
    )


def test_run_phase_customer_and_judge_keep_the_simulator_key(both_keys, monkeypatch):
    """hosted_entrypoint's customer (Claude and ADK) and judge never use the authoring key."""
    import requests
    from google.adk.models import Gemini

    from fi.alk.harness import judge
    from fi.alk.harness.backends.vertex_gemini import _llm
    from fi.alk.harness.contract import AgentContract
    from fi.alk.harness.run.conversation import customer_stage
    from fi.alk.harness.scenario import Scenario

    _run_phase_starts(monkeypatch)
    import os

    assert "ALK_AUTHORING_GATEWAY_API_KEY" not in os.environ

    stage = customer_stage(Scenario(name="refund"), AgentContract(agent="shop"))
    # The Claude backend opens every stage through provider_env(spec.model).
    assert provider_env(stage._spec.model)["ANTHROPIC_AUTH_TOKEN"] == SIMULATOR_KEY
    # The ADK backend builds every stage's model with _llm.
    llm = _llm(stage._spec.model)
    assert isinstance(llm, Gemini) and llm.client_kwargs["api_key"] == SIMULATOR_KEY

    sent = []

    class Answer:
        def raise_for_status(self):
            return None

        def json(self):
            return {"choices": [{"message": {"content": "{}"}}], "usage": {}}

    def post(url, headers, json, timeout):
        sent.append(headers["Authorization"])
        return Answer()

    monkeypatch.setattr(requests, "post", post)
    judge.chat_completion([{"role": "user", "content": "grade"}], [], False)
    assert sent == [f"Bearer {SIMULATOR_KEY}"]


def test_run_phase_keeps_the_simulator_key_even_with_a_ledger(both_keys, monkeypatch, tmp_path):
    """Once the run phase drops the key, no ledger it keeps later can bring it back."""
    _run_phase_starts(monkeypatch)
    spend.journal_to(tmp_path / "cost.json")
    assert provider_env()["ANTHROPIC_AUTH_TOKEN"] == SIMULATOR_KEY
    assert agentcc.authoring_gateway().api_key == SIMULATOR_KEY


def test_hosted_secret_loader_ignores_authoring_key(tmp_path):
    """The run phase's secret file never supplies the authoring key."""
    from fi.alk.harness.hosted_entrypoint import load_simulator_secret_values

    path = tmp_path / "simulator-secrets.json"
    path.write_text(
        json.dumps(
            {
                "ALK_AUTHORING_GATEWAY_API_KEY": "scoped-key",
                "AGENTCC_API_KEY": SIMULATOR_KEY,
            }
        )
    )
    values = load_simulator_secret_values(path)
    assert "ALK_AUTHORING_GATEWAY_API_KEY" not in values
    assert values["AGENTCC_API_KEY"] == SIMULATOR_KEY


def test_isolated_chat_worker_never_receives_the_authoring_key():
    """The isolated customer worker and the in-process one use the same (simulator) key."""
    from fi.alk.harness.chat_worker import _CHAT_ENV

    assert "ALK_AUTHORING_GATEWAY_API_KEY" not in _CHAT_ENV
    assert {"AGENTCC_API_KEY", "ALK_CLAUDE_GATEWAY_API_KEY"} <= _CHAT_ENV
