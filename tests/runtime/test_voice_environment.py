from __future__ import annotations

import asyncio
import logging

import pytest

# Its voice runs start the LiveKit engine, which needs the livekit extra; without it, skip the file.
pytest.importorskip("livekit")

from fi.simulate.hosted.child_entrypoint import _build_voice_spec
from fi.simulate.hosted.job import RunnerMode, StartRunnerJob, VoiceRunConfig
from fi.simulate.registry import environment_registry
from fi.simulate.runtime import RunStatus
from fi.simulate.runtime.runner import SimulationRunner
from fi.simulate.simulation.models import (
    TestCaseResult as _TestCaseResult,
    TestReport as _TestReport,
)


def _voice_job(mode: RunnerMode = RunnerMode.VOICE_WEBRTC) -> StartRunnerJob:
    return StartRunnerJob(
        job_id="job_voice_1",
        mode=mode,
        voice=VoiceRunConfig(
            agent_definition={
                "name": "probe-agent",
                "system_prompt": "You are a support agent.",
                "agent_name": "target-agent",
                "transport": {"kind": "webrtc"},
            },
            scenario={
                "name": "voice-probe",
                "dataset": [
                    {"persona": {"name": "Sam"}, "situation": "s", "outcome": "o"}
                ],
            },
            livekit_runtime={
                "url": "wss://livekit.example.com",
                "room_name": "sim-room",
                "api_key_env": "LIVEKIT_API_KEY",
                "api_secret_env": "LIVEKIT_API_SECRET",
            },
            params={"max_seconds": 120, "record_audio": False},
        ),
    )


def _legacy(persona, *, failed: bool = False) -> _TestReport:
    if failed:
        return _TestReport(
            results=[
                _TestCaseResult(
                    persona=persona,
                    transcript="x",
                    messages=[],
                    metadata={
                        "status": "failed",
                        "failure": {
                            "stage": "running",
                            "code": "boom",
                            "message": "boom",
                            "retryable": False,
                        },
                    },
                )
            ]
        )
    return _TestReport(
        results=[
            _TestCaseResult(
                persona=persona,
                transcript="Sim: hi\nAgent: done",
                messages=[{"role": "assistant", "content": "done"}],
                metadata={"engine": "livekit"},
            )
        ]
    )


def test_voice_environment_registered() -> None:
    assert environment_registry.has("voice")


def test_build_voice_spec_is_secret_free_and_shaped() -> None:
    spec = _build_voice_spec(_voice_job())
    assert spec.environment.adapter == "voice"
    assert spec.target.adapter == "webrtc"
    assert spec.environment.config["agent_definition"]["name"] == "probe-agent"
    # outer runner deadline clears the call budget
    assert spec.execution.timeout.run_seconds >= 180
    # SimulationSpec validation (incl. _reject_resolved_secrets) passed
    assert spec.spec_hash


def test_sip_transport_selects_sip_target_adapter() -> None:
    job = _voice_job(mode=RunnerMode.VOICE_SIP)
    job.voice.agent_definition["transport"] = {
        "kind": "sip_outbound",
        "sip_trunk_id": "trunk_1",
        "sip_call_to": "+15551230000",
        "sip_number": "+15559990000",
    }
    spec = _build_voice_spec(job)
    assert spec.target.adapter == "sip_outbound"


def test_voice_runs_through_simulation_runner(monkeypatch) -> None:
    spec = _build_voice_spec(_voice_job())
    persona = spec.scenario.dataset[0]

    async def fake_run_voice_simulation(**kwargs):
        assert kwargs["agent_definition"].name == "probe-agent"
        assert kwargs["scenario"].name == "voice-probe"
        assert kwargs["simulation_run_id"] == spec.run_id
        assert kwargs["max_seconds"] == 120
        return _legacy(persona)

    monkeypatch.setattr(
        "fi.simulate.voice.run_voice_simulation", fake_run_voice_simulation
    )
    report = asyncio.run(SimulationRunner().run(spec))
    assert report.status == RunStatus.COMPLETED
    assert report.test_cases[0].result.transcript


def test_hosted_voice_params_drops_unknown_platform_keys(monkeypatch, caplog) -> None:
    """run_voice_simulation is keyword-only with a closed parameter list, so a
    platform-sent params key it doesn't know (e.g. a leased-DID slot key the
    hosted runner splats into voice.params) must be dropped before the call
    instead of raising TypeError and killing the run. No livekit import
    needed: run_voice_simulation is monkeypatched at the exact module
    attribute the plugin calls."""
    job = _voice_job()
    job.voice.params["inbound_did"] = "+15557654321"
    spec = _build_voice_spec(job)
    persona = spec.scenario.dataset[0]
    seen: dict = {}

    # Closed signature (no **kwargs) mirroring the real run_voice_simulation's
    # accepted names for this test's params — deliberately omits inbound_did.
    async def fake_run_voice_simulation(
        *,
        agent_definition,
        livekit_runtime=None,
        scenario=None,
        simulator=None,
        simulation_run_id=None,
        on_case_complete=None,
        on_case_start=None,
        max_seconds=45.0,
        record_audio=False,
    ):
        seen["max_seconds"] = max_seconds
        seen["record_audio"] = record_audio
        return _legacy(persona)

    monkeypatch.setattr(
        "fi.simulate.voice.run_voice_simulation", fake_run_voice_simulation
    )
    with caplog.at_level(logging.WARNING, logger="fi.simulate.environments.voice"):
        report = asyncio.run(SimulationRunner().run(spec))

    assert report.status == RunStatus.COMPLETED
    # the call succeeded, proving inbound_did never reached the closed kwargs
    assert seen == {"max_seconds": 120, "record_audio": False}
    warnings = [r for r in caplog.records if r.message == "hosted_voice_params_ignored"]
    assert len(warnings) == 1
    assert warnings[0].keys == ["inbound_did"]


def test_hosted_voice_params_drops_plugin_owned_keys(monkeypatch, caplog) -> None:
    """A voice.params key that names a kwarg VoiceEnvironmentPlugin.run already
    passes explicitly (e.g. scenario) must be dropped by the filter before the
    call, not forwarded via **params — else run_voice_simulation raises
    TypeError: got multiple values for keyword argument 'scenario'. The fake
    signature below still accepts scenario as a named parameter (mirroring the
    real one), so this only passes if the filter reserves plugin-owned names
    itself rather than relying on the signature to reject them."""
    job = _voice_job()
    job.voice.params["scenario"] = "bogus-collision-value"
    spec = _build_voice_spec(job)
    persona = spec.scenario.dataset[0]
    seen: dict = {}

    async def fake_run_voice_simulation(
        *,
        agent_definition,
        livekit_runtime=None,
        scenario=None,
        simulator=None,
        simulation_run_id=None,
        on_case_complete=None,
        on_case_start=None,
        max_seconds=45.0,
        record_audio=False,
    ):
        seen["scenario"] = scenario
        return _legacy(persona)

    monkeypatch.setattr(
        "fi.simulate.voice.run_voice_simulation", fake_run_voice_simulation
    )
    with caplog.at_level(logging.WARNING, logger="fi.simulate.environments.voice"):
        report = asyncio.run(SimulationRunner().run(spec))

    assert report.status == RunStatus.COMPLETED
    # the plugin's own scenario reached the call, not the bogus params value
    assert seen["scenario"] is spec.scenario
    warnings = [r for r in caplog.records if r.message == "hosted_voice_params_ignored"]
    assert len(warnings) == 1
    assert warnings[0].keys == ["scenario"]


def _agent_def(**overrides):
    from fi.simulate.agent.definition import AgentDefinition

    base = {"name": "a", "system_prompt": "p"}
    base.update(overrides)
    return AgentDefinition.model_validate(base)


def test_required_env_parity_across_transport_kinds() -> None:
    """Profiles reproduce the old voice._voice_required_env branches exactly
    (ordered, deduped, empty-strings dropped)."""
    from fi.simulate.voice import _voice_required_env

    base = ["LIVEKIT_API_KEY", "LIVEKIT_API_SECRET"]

    webrtc = _agent_def(agent_name="t", transport={"kind": "webrtc"})
    assert _voice_required_env(webrtc, None, []) == base

    vapi_web = _agent_def(transport={"kind": "vapi_websocket"})
    assert _voice_required_env(vapi_web, None, []) == [
        *base,
        "VAPI_API_KEY",
        "VAPI_ASSISTANT_ID",
    ]

    retell_web = _agent_def(transport={"kind": "retell_webcall"})
    assert _voice_required_env(retell_web, None, []) == [
        *base,
        "RETELL_API_KEY",
        "RETELL_AGENT_ID",
    ]

    sip_in = _agent_def(
        agent_name="t",
        transport={"kind": "sip_inbound"},
    )
    assert _voice_required_env(sip_in, None, []) == [*base, "LIVEKIT_INBOUND_TRUNK_ID"]

    sip_in_vapi = _agent_def(
        transport={"kind": "sip_inbound", "inbound_call_originator": "vapi"},
        provider_evidence={
            "provider": "vapi",
            "call_id_source": "originator_response",
        },
    )
    assert _voice_required_env(sip_in_vapi, None, []) == [
        *base,
        "LIVEKIT_INBOUND_TRUNK_ID",
        "VAPI_API_KEY",
        "VAPI_ASSISTANT_ID",
        "VAPI_PHONE_NUMBER_ID",
        "LIVEKIT_INBOUND_DID",
    ]

    sip_in_retell_with_fields = _agent_def(
        transport={
            "kind": "sip_inbound",
            "inbound_call_originator": "retell",
            "originator_agent_id": "agent_123",
            "originator_from_number": "+14155550123",
        },
        provider_evidence={
            "provider": "retell",
            "call_id_source": "originator_response",
        },
    )
    assert _voice_required_env(sip_in_retell_with_fields, None, []) == [
        *base,
        "LIVEKIT_INBOUND_TRUNK_ID",
        "RETELL_API_KEY",
        "LIVEKIT_INBOUND_DID",
    ]

    sip_in_retell_without_fields = _agent_def(
        transport={"kind": "sip_inbound", "inbound_call_originator": "retell"},
        provider_evidence={
            "provider": "retell",
            "call_id_source": "originator_response",
        },
    )
    assert _voice_required_env(sip_in_retell_without_fields, None, []) == [
        *base,
        "LIVEKIT_INBOUND_TRUNK_ID",
        "RETELL_API_KEY",
        "RETELL_AGENT_ID",
        "RETELL_FROM_NUMBER",
        "LIVEKIT_INBOUND_DID",
    ]


def test_retell_evidence_source_reads_api_key_from_env(monkeypatch) -> None:
    """RetellEvidenceSource(config) with no api_key argument falls back to
    RETELL_API_KEY from the environment (mirrors Vapi's from_env())."""
    from fi.simulate.agent.definition import ProviderEvidenceConfig
    from fi.simulate.evidence.providers.retell import RetellEvidenceSource

    monkeypatch.setenv("RETELL_API_KEY", "env-retell-key")
    source = RetellEvidenceSource(
        ProviderEvidenceConfig(
            provider="retell",
            call_id_source="originator_response",
        )
    )
    assert source._api_key == "env-retell-key"
    # The attribute alone doesn't prove the key reaches the wire; the header does.
    assert source._client.headers["Authorization"] == "Bearer env-retell-key"


def test_profile_flags_for_target_adapters() -> None:
    from fi.simulate.endpoints.profiles import get_profile

    assert get_profile("sip_outbound").is_sip
    assert get_profile("sip_outbound").places_outbound_call
    assert get_profile("vapi_websocket").uses_web_audio_bridge
    assert get_profile("vapi_websocket").bridge_provider == "vapi"
    assert get_profile("vapi_websocket").evidence_provider == "vapi"
    assert get_profile("retell_webcall").bridge_provider == "retell"
    assert get_profile("webrtc").is_sip is False
    assert get_profile("webrtc").uses_web_audio_bridge is False


def test_voice_goal_machine_noop_without_declared_goal() -> None:
    from fi.simulate.environments.voice import VoiceEnvironmentPlugin
    from fi.simulate.simulation.models import Persona, Scenario

    scenario = Scenario(
        name="no-goal",
        dataset=[Persona(persona={"name": "S"}, situation="s", outcome="o")],
    )
    report = _legacy(scenario.dataset[0])
    VoiceEnvironmentPlugin._attach_goal_machine(scenario, report)
    assert "goal_machine" not in report.results[0].metadata


def test_voice_goal_machine_attaches_with_declared_goal() -> None:
    from fi.simulate.environments.voice import VoiceEnvironmentPlugin
    from fi.simulate.simulation.models import Persona, Scenario, ScenarioGoal

    scenario = Scenario(
        name="with-goal",
        dataset=[Persona(persona={"name": "S"}, situation="s", outcome="o")],
        goal=ScenarioGoal(states=["greeted", "resolved"], success_state="resolved"),
    )
    report = _legacy(scenario.dataset[0])
    VoiceEnvironmentPlugin._attach_goal_machine(scenario, report)
    gm = report.results[0].metadata.get("goal_machine")
    assert gm is not None
    assert gm["stop_reason"] is None
    assert "states_reached" in gm and "checks" in gm


@pytest.mark.parametrize("state,passed", [(None, None), ({}, False), ({"saved": True}, True)])
def test_voice_settle_distinguishes_unmeasured_from_failed(state, passed) -> None:
    from fi.simulate.environments.voice import VoiceEnvironmentPlugin
    from fi.simulate.simulation.models import Persona, Scenario, ScenarioGoal, VerificationSpec

    scenario = Scenario(
        name="voice-goal",
        dataset=[Persona(persona={"name": "S"}, situation="s", outcome="o")],
        goal=ScenarioGoal(states=["saved"], success_state="saved"),
        verification=VerificationSpec(checks=[
            {"name": "saved", "kind": "state_predicate", "rung": "settle", "path": "saved", "value": True},
            {"name": "closed", "kind": "world_success_condition", "rung": "settle"},
        ]),
    )
    case = _legacy(scenario.dataset[0]).results[0]
    case.tool_calls.append({"name": "save", "result": {"saved": True}})
    if state is not None:
        case.metadata["environment_state"] = state
    VoiceEnvironmentPlugin._attach_goal_to_case(scenario, case)
    goal = case.metadata["goal_machine"]
    assert {c["name"]: c["passed"] for c in goal["checks"]} == {"saved": passed, "closed": None}
    assert goal["states_reached"] == (["saved"] if passed else [])
    assert goal["stop_reason"] == ("goal_success" if passed else None)


def test_voice_all_cases_failed_downgrades_to_failed(monkeypatch) -> None:
    spec = _build_voice_spec(_voice_job())
    persona = spec.scenario.dataset[0]

    async def fake(**kwargs):
        return _legacy(persona, failed=True)

    monkeypatch.setattr("fi.simulate.voice.run_voice_simulation", fake)
    report = asyncio.run(SimulationRunner().run(spec))
    assert report.status == RunStatus.FAILED
    assert report.failure is not None


def test_a_person_s_stop_reaches_the_live_voice_call_and_is_cleared_after_it() -> None:
    from fi.simulate.simulation.engines.livekit import STOP_CHECK

    job = _voice_job()
    spec = _build_voice_spec(job)
    persona = spec.scenario.dataset[0]
    stopped = {"now": False}
    seen: dict = {}

    async def fake_run_voice_simulation(**_kwargs):
        check = STOP_CHECK.get()
        seen["before"] = check()
        stopped["now"] = True
        seen["after"] = check()
        return _legacy(persona)

    import fi.simulate.voice as voice_api

    original = voice_api.run_voice_simulation
    voice_api.run_voice_simulation = fake_run_voice_simulation
    try:
        report = asyncio.run(SimulationRunner().run(spec, stop_when=lambda _messages, _persona: stopped["now"]))
    finally:
        voice_api.run_voice_simulation = original

    assert report.status == RunStatus.COMPLETED
    # The engine reads the person's Stop while the call runs, and nothing of it is left for the next run.
    assert seen == {"before": False, "after": True}
    assert STOP_CHECK.get() is None
