from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

# Its LiveKit model and engine imports below need the livekit extra; without it, skip the file.
pytest.importorskip("livekit")

from fi.alk._paths import project_root
from fi.alk.studio import _generate
from fi.simulate.agent.definition import (
    AgentDefinition,
    LLMConfig,
    ProviderEvidenceConfig,
)
from fi.simulate.endpoints.vapi import VapiCallOriginator
from fi.simulate.evidence.providers.base import EvidenceContext
from fi.simulate.evidence.providers.vapi import (
    VapiEvidenceSource,
    _extract_vapi_recording_urls,
)
from fi.simulate.simulation import generator, livekit_models
from fi.simulate.simulation.engines import livekit


def _agent(**updates: object) -> AgentDefinition:
    values = {
        "name": "support-agent",
        "url": "wss://livekit.example.com",
        "room_name": "support-room",
        "system_prompt": "Help the caller.",
    }
    values.update(updates)
    return AgentDefinition(**values)


@pytest.mark.parametrize(
    "config",
    [
        LLMConfig(provider="openai", model="gpt-4.1-mini", temperature=0.2),
        LLMConfig(provider="google", model="gemini-2.5-flash", temperature=0.4),
    ],
)
def test_scenario_generator_uses_configured_llm_provider(
    monkeypatch: pytest.MonkeyPatch,
    config: LLMConfig,
) -> None:
    captured: list[LLMConfig] = []

    class FakeStream:
        async def to_str_iterable(self):
            yield '{"personas":[{"persona":{"name":"Priya"},"situation":"Needs help.","outcome":"Resolved."}]}'

    class FakeLLM:
        def chat(self, *, chat_ctx):
            assert chat_ctx.items
            return FakeStream()

    def build_llm(value: LLMConfig) -> FakeLLM:
        captured.append(value)
        return FakeLLM()

    # The generator imports the builder lazily inside __init__, so the name
    # resolves in livekit_models at call time, never on the generator module.
    monkeypatch.setattr(livekit_models, "build_livekit_llm", build_llm)

    personas = asyncio.run(
        generator.ScenarioGenerator(_agent(), llm_config=config).generate(
            "support",
            1,
        )
    )

    assert captured == [config]
    assert personas[0].persona["name"] == "Priya"


def test_managed_room_uses_rendered_values_and_invocation_uniqueness() -> None:
    runtime = livekit.LiveKitSimulatorRuntime(
        url="wss://livekit.example.com",
        room_name="sdk {run_id} {index}",
        room_mode="managed",
    )

    first = livekit._resolve_room_name(
        runtime,
        run_id="run-a",
        test_case_id="case-aaaaaaaaaaaa",
        index=4,
        invocation_id="first-invocation",
    )
    second = livekit._resolve_room_name(
        runtime,
        run_id="run-a",
        test_case_id="case-aaaaaaaaaaaa",
        index=4,
        invocation_id="second-invocation",
    )

    assert first.startswith("sdk-run-a-4-first-invocation-")
    assert first != second


def test_external_room_preserves_caller_controlled_name() -> None:
    runtime = livekit.LiveKitSimulatorRuntime(
        url="wss://livekit.example.com",
        room_name="operator/{run_id}/{invocation_id}",
        room_mode="external",
    )

    room_name = livekit._resolve_room_name(
        runtime,
        run_id="run-a",
        test_case_id="case-a",
        index=0,
        invocation_id="invocation-a",
    )

    assert room_name == "operator/run-a/invocation-a"


def test_agent_first_silence_requires_bidirectional_messages() -> None:
    session = SimpleNamespace(
        history=SimpleNamespace(
            items=[
                SimpleNamespace(type="message", role="assistant", text_content="Hello"),
                SimpleNamespace(type="message", role="user", text_content="Thanks"),
            ]
        )
    )

    asyncio.run(
        asyncio.wait_for(
            livekit._wait_for_agent_first_silence(session, timeout_seconds=0.01),
            timeout=1,
        )
    )


def test_vapi_polling_window_matches_caller_and_callee_numbers(tmp_path: Path) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/phone-number":
            return httpx.Response(403)
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "calls": [
                    {
                        "id": "wrong-call",
                        "customer": {"number": "+14155550101"},
                        "phoneNumber": {"number": "+14155550202"},
                    },
                    {
                        "id": "matched-call",
                        "customer": {"number": "+14155550100"},
                        "phoneNumber": {"number": "+14155550200"},
                        "createdAt": "2026-07-30T10:00:00Z",
                    },
                ]
            },
        )

    async def run() -> str | None:
        client = httpx.AsyncClient(
            base_url="https://api.vapi.ai",
            transport=httpx.MockTransport(handler),
        )
        source = VapiEvidenceSource(
            ProviderEvidenceConfig(
                provider="vapi",
                call_id_source="polling_window",
                polling_window_seconds=60,
            ),
            api_key="test-key",
            client=client,
        )
        await source.connect(
            EvidenceContext(
                run_id="run-vapi",
                test_case_id="case-vapi",
                case_directory=tmp_path,
                started_at=datetime(2026, 7, 30, 10, 0, tzinfo=timezone.utc),
                caller_phone="+14155550100",
                callee_phone="+14155550200",
            )
        )
        call_id = await source._locate_call_id()
        await client.aclose()
        return call_id

    assert asyncio.run(run()) == "matched-call"
    assert requests[0].url.path == "/call"
    assert "createdAtGt" in str(requests[0].url)
    assert "createdAtLt" in str(requests[0].url)


@pytest.mark.parametrize(
    ("callee", "expected_call_id"),
    [("+14155550200", "call-1"), ("+14155550202", None)],
    ids=["saved-number", "unlisted-number"],
)
def test_vapi_polling_window_requires_a_confirmed_callee(
    tmp_path: Path, callee: str, expected_call_id: str | None
) -> None:
    caller = "+14155550100"
    lookups = 0
    calls = [
        {
            "id": f"call-{i}",
            "customer": {"number": caller},
            "phoneNumberId": f"number-{i}",
            "createdAt": f"2026-07-30T10:00:0{i}Z",
        }
        for i in (1, 2)
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal lookups
        if request.url.path == "/phone-number":
            lookups += 1
            return httpx.Response(
                200,
                json=[
                    {"id": "number-2", "number": "+14155550201"},
                    {"id": "number-1", "number": "+1 (415) 555-0200"},
                ],
            )
        if request.url.path == "/call/call-1":
            return httpx.Response(200, json={"status": "ended"})
        assert request.url.path == "/call"
        return httpx.Response(200, json=calls)

    async def run() -> None:
        async with httpx.AsyncClient(
            base_url="https://api.vapi.ai", transport=httpx.MockTransport(handler)
        ) as client:
            source = VapiEvidenceSource(
                ProviderEvidenceConfig(
                    provider="vapi",
                    call_id_source="polling_window",
                    polling_window_seconds=60,
                    poll_deadline_seconds=0.01,
                    poll_interval_seconds=0.01,
                ),
                api_key="test-key",
                client=client,
            )
            await source.connect(
                EvidenceContext(
                    run_id="run-vapi",
                    test_case_id="case-vapi",
                    case_directory=tmp_path,
                    started_at=datetime(2026, 7, 30, 10, 0, tzinfo=timezone.utc),
                    caller_phone=caller,
                    callee_phone=callee,
                )
            )
            result = await source.fetch_final()
            if expected_call_id is None:
                assert not result.summary.available
                assert result.summary.metadata["reason"] == "vapi_call_not_matched"
            else:
                assert result.summary.available
                assert result.summary.metadata["call_id"] == expected_call_id

    asyncio.run(run())
    assert lookups == 1


def test_vapi_teardown_evidence_keeps_raw_reason_and_marks_sdk_source(
    tmp_path: Path,
) -> None:
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200))
    )
    source = VapiEvidenceSource(
        ProviderEvidenceConfig(provider="vapi", call_id_source="originator_response"),
        api_key="test-key",
        client=client,
    )

    async def connect() -> None:
        await source.connect(
            EvidenceContext(
                run_id="run-vapi",
                test_case_id="case-vapi",
                case_directory=tmp_path,
                started_at=datetime.now(timezone.utc),
                termination_source="vapi_originator_cleanup",
            )
        )

    asyncio.run(connect())
    summary = source._summarize(
        {"status": "ended", "endedReason": "call-deleted"},
        "call-123",
        [],
    )
    asyncio.run(client.aclose())

    assert summary.metadata["ended_reason"] == "call-deleted"
    assert summary.metadata["ended_reason_interpretation"] == "sdk_originator_teardown"


def test_vapi_recording_download_uses_authenticated_artifact_endpoint() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.host == "api.vapi.ai":
            assert request.url.path == "/call/call-123/stereo-recording"
            assert request.headers["Authorization"] == "Bearer test-key"
            return httpx.Response(
                302,
                headers={"Location": "https://storage.example/signed-recording"},
            )
        assert "Authorization" not in request.headers
        return httpx.Response(200, content=b"recording-bytes")

    async def run() -> bytes:
        client = httpx.AsyncClient(
            base_url="https://api.vapi.ai",
            headers={"Authorization": "Bearer test-key"},
            transport=httpx.MockTransport(handler),
        )
        source = VapiEvidenceSource(
            ProviderEvidenceConfig(
                provider="vapi",
                call_id_source="originator_response",
            ),
            api_key="test-key",
            client=client,
        )
        try:
            return await source._get_recording("call-123", "stereo")
        finally:
            await client.aclose()

    assert asyncio.run(run()) == b"recording-bytes"
    assert len(requests) == 2


def test_vapi_recording_discovery_supports_current_and_legacy_payloads() -> None:
    current = _extract_vapi_recording_urls(
        {
            "artifact": {
                "recording": {
                    "mono": {"combinedUrl": "private-mono"},
                    "stereoUrl": "private-stereo",
                }
            }
        }
    )
    legacy = _extract_vapi_recording_urls(
        {
            "artifact": {
                "recordingUrl": "legacy-mono",
                "stereoRecordingUrl": "legacy-stereo",
            }
        }
    )

    assert current["combined"] == "private-mono"
    assert current["stereo"] == "private-stereo"
    assert legacy["combined"] == "legacy-mono"
    assert legacy["stereo"] == "legacy-stereo"


def test_vapi_evidence_keeps_tool_call_identities(tmp_path: Path) -> None:
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200))
    )
    source = VapiEvidenceSource(
        ProviderEvidenceConfig(provider="vapi", call_id_source="originator_response"),
        api_key="test-key",
        client=client,
    )

    async def run() -> dict:
        await source.connect(
            EvidenceContext(
                run_id="run-vapi",
                test_case_id="case-vapi",
                case_directory=tmp_path,
                started_at=datetime.now(timezone.utc),
            )
        )
        summary = source._summarize(
            {
                "status": "ended",
                "messages": [
                    {
                        "toolCalls": [
                            {
                                "id": "call-end",
                                "function": {
                                    "name": "endCall",
                                    "arguments": {"reason": "resolved"},
                                },
                            }
                        ],
                    },
                    {
                        "toolCallResultList": [
                            {
                                "toolCallId": "call-end",
                                "name": "endCall",
                                "result": "ok",
                            }
                        ],
                    },
                ],
            },
            "call-123",
            [],
        )
        await client.aclose()
        return summary.metadata

    metadata = asyncio.run(run())

    assert metadata["tool_calls"] == [
        {
            "id": "call-end",
            "name": "endCall",
            "arguments": {"reason": "resolved"},
        }
    ]
    assert metadata["tool_results"] == [
        {"tool_call_id": "call-end", "name": "endCall", "result": "ok"}
    ]


def test_vapi_originator_supports_provider_managed_phone_number() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/phone-number/phone-123":
            return httpx.Response(200, json={"provider": "vapi"})
        return httpx.Response(
            201,
            json={"id": "call-123", "status": "queued"},
        )

    async def run() -> None:
        client = httpx.AsyncClient(
            base_url="https://api.vapi.ai",
            transport=httpx.MockTransport(handler),
        )
        originator = VapiCallOriginator(
            api_key="test-key",
            assistant_id="assistant-123",
            phone_number_id="phone-123",
            destination="+14155550100",
            client=client,
        )
        call = await originator.start()
        await client.aclose()
        assert call.call_id == "call-123"
        assert call.status == "queued"

    asyncio.run(run())
    paths = [request.url.path for request in requests]
    assert "/assistant/assistant-123" in paths
    assert "/phone-number/phone-123" in paths
    assert paths[-1] == "/call"


def test_platform_agent_updates_version_instead_of_creating_new_definition(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = SimpleNamespace(
        api_key="api-key",
        secret_key="secret-key",
        api_url="https://platform.example",
    )
    payload, _ = _generate._agent_payload(_agent(system_prompt="Updated prompt."))
    calls: list[tuple[str, str]] = []

    def request_json(url, _headers, *, method="GET", payload=None, timeout=30.0):
        del payload, timeout
        calls.append((method, url))
        if url.startswith("https://platform.example/simulate/agent-definitions/?"):
            return {"results": [{"id": "agent-123", "agent_name": payload_name}]}
        if url.endswith("/agent-123/"):
            return {
                "active_version": {
                    "id": "version-1",
                    "commit_message": "Agent Learning Kit configuration stale",
                }
            }
        if url.endswith("/agent-123/versions/create/"):
            return {"version": {"id": "version-2"}}
        raise AssertionError(url)

    payload_name = payload["agent_name"]
    monkeypatch.setattr(_generate, "_request_json", request_json)

    reference = _generate.ensure_platform_agent(
        _agent(system_prompt="Updated prompt."),
        config=config,
    )

    assert reference.agent_definition_id == "agent-123"
    assert reference.agent_version_id == "version-2"
    assert (
        "POST",
        "https://platform.example/simulate/agent-definitions/agent-123/versions/create/",
    ) in calls
    assert not any(url.endswith("/agent-definitions/create/") for _, url in calls)


def test_platform_scenario_reuses_existing_name_for_agent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = SimpleNamespace(
        api_key="api-key",
        secret_key="secret-key",
        api_url="https://platform.example",
    )
    fetched: dict[str, object] = {}

    def request_json(url, _headers, *, method="GET", payload=None, timeout=30.0):
        del method, payload, timeout
        assert url.startswith("https://platform.example/simulate/scenarios/?")
        return {"results": [{"id": "scenario-123", "name": "repeatable"}]}

    def fetch(scenario_id, **kwargs):
        fetched["scenario_id"] = scenario_id
        fetched.update(kwargs)
        return "reused-scenario"

    monkeypatch.setattr(_generate, "_request_json", request_json)
    monkeypatch.setattr(_generate, "fetch_scenario", fetch)

    result = _generate.generate_scenario(
        _generate.PlatformScenarioRequest(
            name="repeatable",
            platform_agent_definition_id="agent-123",
        ),
        config=config,
    )

    assert result == "reused-scenario"
    assert fetched["scenario_id"] == "scenario-123"
    assert fetched["platform_agent_definition_id"] == "agent-123"


def test_project_root_discovers_source_tree_and_rejects_unrelated_path(
    tmp_path: Path,
) -> None:
    root = tmp_path / "kit"
    source = root / "src" / "fi" / "alk" / "nested"
    source.mkdir(parents=True)
    (root / "pyproject.toml").write_text("[project]\nname = 'kit'\n")
    module = source / "module.py"
    module.write_text("pass\n")

    assert project_root(module) == root
    with pytest.raises(RuntimeError, match="agent_learning_kit_project_root_not_found"):
        project_root(tmp_path / "unrelated")


def test_adapter_discovery_without_getmembers_static_finds_what_python_311_finds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Python 3.10 has no inspect.getmembers_static. Its fallback starts from dir() as 3.11 does, so a custom
    __dir__ hides the same methods and the 24-method cap keeps the same ones."""
    import inspect

    from fi.simulate.agent.frameworks import _adapter_public_callable_names

    class Base:
        def answer_question(self):
            return "answer"

    class Agent(Base):
        def aaa_hidden(self):
            return "hidden"

        def __dir__(self):
            return [name for name in object.__dir__(self) if name != "aaa_hidden"]

    for index in range(25):
        setattr(Agent, f"tool_{index:02d}", lambda self: None)
    agent = Agent()
    agent.review_answer = lambda: None  # type: ignore[attr-defined]

    # Inherited and instance methods are found; the hidden one would sort first and push tool_21 past the cap.
    expected = ["answer_question", "review_answer", *(f"tool_{index:02d}" for index in range(22))]
    if hasattr(inspect, "getmembers_static"):
        assert _adapter_public_callable_names(agent) == expected
    monkeypatch.delattr(inspect, "getmembers_static", raising=False)
    assert _adapter_public_callable_names(agent) == expected


import json


def _keyed_sync(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[dict]:
    """Keys set, collector reachable, and every emit observed as a success; returns the sent root attributes."""
    from fi.alk.telemetry import _emit, _sync

    sent: list[dict] = []

    def _emit_stub(**kwargs: object) -> dict:
        sent.append(dict(kwargs["root_attrs"]))
        return {"status": "synced", "trace_id": "a" * 32, "reason": None}

    monkeypatch.setenv("AGENT_LEARNING_LEDGER_PATH", str(tmp_path / "ledger"))
    monkeypatch.setenv("FI_API_KEY", "k")
    monkeypatch.setenv("FI_SECRET_KEY", "s")
    monkeypatch.setenv("AGENT_LEARNING_PROJECT_ID", "proj-1")
    monkeypatch.delenv("AGENT_LEARNING_TELEMETRY", raising=False)
    monkeypatch.setattr(_sync, "_collector_reachable", lambda base, timeout=3.0: (True, "ok"))
    monkeypatch.setattr(_emit, "keyed_emit", _emit_stub)
    return sent


def test_content_sync_records_the_metadata_it_sent_and_forget_names_the_account_copy(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from fi.alk import telemetry
    from fi.alk.cli import main
    from fi.alk.telemetry import _sync

    sent = _keyed_sync(monkeypatch, tmp_path)
    ledger = telemetry.RunLedger()
    row = ledger.append(
        telemetry.build_ledger_row(
            {
                "status": "passed",
                "summary": {"verdict": "pass"},
                "manifest": {"name": "content-sync"},
                "capture": {"redaction": {"API_TOKEN": "mask"}, "reviewed": True},
            }
        )
    )
    assert _sync.content_sync_admissible(row)

    assert _sync.sync_run(row, ledger=ledger)["channel"] == "metadata"
    content_ledger = telemetry.RunLedger(tmp_path / "content")
    result = _sync.sync_run(row, content=True, ledger=content_ledger)

    # --content sends the same metadata row, so the cursor says so.
    assert sent[0] == sent[1]
    assert result["status"] == "synced"
    assert result["channel"] == "metadata"
    assert content_ledger.read_cursor()["synced"][row["run_id"]] == "metadata"
    # A content sync of a run already synced as metadata sends nothing again.
    assert _sync.sync_run(row, content=True, ledger=ledger)["status"] == "noop"
    assert len(sent) == 2

    capsys.readouterr()
    assert main(["runs", "forget", row["run_id"][:8], "--content", "--yes"]) == 0
    assert "synced to your account" in capsys.readouterr().out


def test_an_auto_mode_emit_is_recorded_and_forget_names_the_account_copy(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from fi.alk import telemetry
    from fi.alk.cli import main
    from fi.alk.telemetry import _run, _sync

    sent = _keyed_sync(monkeypatch, tmp_path)
    monkeypatch.setenv("AGENT_LEARNING_SYNC", "auto")

    first, second = (
        _run.emit_run(kind="benchmark", name=name, metrics={"pass_rate": 1.0})
        for name in ("auto-sync", "auto-queued")
    )

    assert [first.status, second.status] == ["synced", "synced"] and len(sent) == 2
    assert all(_sync.LEDGER_ROW_ATTR not in attrs for attrs in sent)
    synced = telemetry.RunLedger().read_cursor()["synced"]
    assert [synced[first.run_id], synced[second.run_id]] == ["trace", "trace"]

    # The auto emit sent the trace, not the ledger row: `runs sync` still sends it.
    assert main(["runs", "sync", first.run_id]) == 0
    assert main(["runs", "sync", "--queued"]) == 0
    rows = [json.loads(attrs[_sync.LEDGER_ROW_ATTR]) for attrs in sent[2:]]
    assert [row["run_id"] for row in rows] == [first.run_id, second.run_id]
    synced = telemetry.RunLedger().read_cursor()["synced"]
    assert [synced[first.run_id], synced[second.run_id]] == ["metadata", "metadata"]

    # A run only emitted so far is an account copy too.
    third = _run.emit_run(kind="benchmark", name="auto-forget")
    assert telemetry.RunLedger().read_cursor()["synced"][third.run_id] == "trace"
    capsys.readouterr()
    assert main(["runs", "forget", third.run_id[:8], "--content", "--yes"]) == 0
    assert "synced to your account" in capsys.readouterr().out


def test_vapi_websocket_connect_enables_heartbeat(monkeypatch) -> None:
    import asyncio
    from types import SimpleNamespace

    from fi.simulate.simulation.bridge import vapi
    from fi.simulate.simulation.bridge.connector import ConnectorConfig
    from fi.simulate.simulation.bridge.vapi import VapiWebSocketConnector

    captured: dict[str, object] = {}

    class _Response:
        status = 201

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def json(self):
            return {
                "id": "call_hb_1",
                "transport": {"websocketCallUrl": "wss://vapi.example/call"},
            }

    class _WS:
        closed = False
        close_code = 1000

        async def close(self) -> None:
            self.closed = True

    class _Session:
        closed = False

        def post(self, _url, *, headers, json):
            return _Response()

        async def ws_connect(self, url, *, heartbeat=None):
            captured["url"] = url
            captured["heartbeat"] = heartbeat
            return _WS()

        async def close(self) -> None:
            self.closed = True

    monkeypatch.setattr(vapi.aiohttp, "ClientSession", lambda: _Session())
    connector = VapiWebSocketConnector(
        ConnectorConfig(
            api_key="test-key",
            assistant_id="assistant_123",
            api_url="https://api.vapi.ai/call",
        )
    )

    async def run() -> None:
        await connector.connect()
        await connector.disconnect()

    asyncio.run(run())
    assert captured["url"] == "wss://vapi.example/call"
    assert captured["heartbeat"] == vapi._WS_HEARTBEAT_SECONDS


def test_vapi_websocket_close_codes_distinguish_clean_end_from_media_loss() -> None:
    import asyncio
    from types import SimpleNamespace

    from fi.simulate.simulation.bridge import vapi
    from fi.simulate.simulation.bridge.connector import ConnectorConfig
    from fi.simulate.simulation.bridge.vapi import VapiWebSocketConnector
    from fi.simulate.simulation.engines.livekit import (
        _classify_bridge_end_cause,
        _conversation_outcome,
    )

    class _StreamWS:
        closed = False

        def __init__(self, close_code: int | None) -> None:
            self.close_code = close_code

        def __aiter__(self):
            self._iter = iter(
                [SimpleNamespace(type=vapi.aiohttp.WSMsgType.BINARY, data=b"audio")]
            )
            return self

        async def __anext__(self):
            try:
                return next(self._iter)
            except StopIteration as exc:
                raise StopAsyncIteration from exc

    async def drain(conn: VapiWebSocketConnector) -> list[tuple[bytes, int]]:
        return [chunk async for chunk in conn.recv_audio()]

    # Abnormal closes (1006 / None) classify as retryable provider_media_lost
    for abnormal_code in (1006, None):
        connector = VapiWebSocketConnector(
            ConnectorConfig(api_key="k", assistant_id="a", api_url="https://api/call")
        )
        connector._ws = _StreamWS(abnormal_code)
        connector._connected = True
        assert asyncio.run(drain(connector)) == [(b"audio", vapi.VAPI_SAMPLE_RATE)]
        assert connector.is_connected is False
        assert connector.end_cause == "media_closed"
        stop_reason = _classify_bridge_end_cause(connector.end_cause)
        assert stop_reason == "provider_media_lost"
        outcome = _conversation_outcome(
            stop_reason,
            [{"role": "assistant", "content": "Hello, how can I help?"}],
            min_turn_messages=4,
            bridge_end_cause=connector.end_cause,
        )
        assert outcome.failure is not None
        assert outcome.failure.code == "provider_media_lost"
        assert outcome.failure.retryable is True
        assert outcome.failure.details == {"bridge_end_cause": "media_closed"}

    # Clean provider closes (1000 / 1001) classify as provider_disconnected
    for clean_code, expected_cause in (
        (1000, "provider_ended:normal_close"),
        (1001, "provider_ended:going_away"),
    ):
        connector = VapiWebSocketConnector(
            ConnectorConfig(api_key="k", assistant_id="a", api_url="https://api/call")
        )
        connector._ws = _StreamWS(clean_code)
        connector._connected = True
        assert asyncio.run(drain(connector)) == [(b"audio", vapi.VAPI_SAMPLE_RATE)]
        assert connector.end_cause == expected_cause
        assert (
            _classify_bridge_end_cause(connector.end_cause) == "provider_disconnected"
        )


def test_vapi_websocket_errors_and_control_events_set_end_cause() -> None:
    import asyncio
    import json
    from types import SimpleNamespace

    from fi.simulate.simulation.bridge import vapi
    from fi.simulate.simulation.bridge.connector import ConnectorConfig
    from fi.simulate.simulation.bridge.vapi import VapiWebSocketConnector
    from fi.simulate.simulation.engines.livekit import _classify_bridge_end_cause

    async def drain(conn: VapiWebSocketConnector) -> list[tuple[bytes, int]]:
        return [chunk async for chunk in conn.recv_audio()]

    # WSMsgType.ERROR -> media_failed
    conn_err = VapiWebSocketConnector(
        ConnectorConfig(api_key="k", assistant_id="a", api_url="https://api/call")
    )

    class _ErrorWS:
        closed = False
        close_code = None

        def __aiter__(self):
            self._iter = iter(
                [SimpleNamespace(type=vapi.aiohttp.WSMsgType.ERROR, data=None)]
            )
            return self

        async def __anext__(self):
            try:
                return next(self._iter)
            except StopIteration as exc:
                raise StopAsyncIteration from exc

    conn_err._ws = _ErrorWS()
    conn_err._connected = True
    assert asyncio.run(drain(conn_err)) == []
    assert conn_err.end_cause == "media_failed"
    assert _classify_bridge_end_cause(conn_err.end_cause) == "provider_media_lost"

    # Recv transport exception -> media_failed
    conn_exc = VapiWebSocketConnector(
        ConnectorConfig(api_key="k", assistant_id="a", api_url="https://api/call")
    )

    class _RaisingWS:
        closed = False
        close_code = None

        def __aiter__(self):
            return self

        async def __anext__(self):
            raise ConnectionResetError("peer reset")

    conn_exc._ws = _RaisingWS()
    conn_exc._connected = True
    assert asyncio.run(drain(conn_exc)) == []
    assert conn_exc.end_cause == "media_failed"

    # Explicit Vapi control event -> provider_ended:<reason> -> provider_disconnected
    conn_ctrl = VapiWebSocketConnector(
        ConnectorConfig(api_key="k", assistant_id="a", api_url="https://api/call")
    )

    class _ReasonWS:
        closed = False
        close_code = 1000

        def __aiter__(self):
            self._iter = iter(
                [
                    SimpleNamespace(
                        type=vapi.aiohttp.WSMsgType.TEXT,
                        data=json.dumps(
                            {
                                "type": "status-update",
                                "status": "ended",
                                "endedReason": "assistant-ended-call",
                            }
                        ),
                    ),
                ]
            )
            return self

        async def __anext__(self):
            try:
                return next(self._iter)
            except StopIteration as exc:
                raise StopAsyncIteration from exc

    conn_ctrl._ws = _ReasonWS()
    conn_ctrl._connected = True
    assert asyncio.run(drain(conn_ctrl)) == []
    assert conn_ctrl.end_cause == "provider_ended:assistant-ended-call"
    assert _classify_bridge_end_cause(conn_ctrl.end_cause) == "provider_disconnected"

    # send_audio transport error -> marks media_failed and closes socket cleanly
    conn_send = VapiWebSocketConnector(
        ConnectorConfig(api_key="k", assistant_id="a", api_url="https://api/call")
    )

    class _BrokenSendWS:
        closed = False

        async def send_bytes(self, _data: bytes) -> None:
            raise ConnectionResetError("socket broken")

        async def close(self) -> None:
            self.closed = True

    broken_ws = _BrokenSendWS()
    conn_send._ws = broken_ws
    conn_send._connected = True
    asyncio.run(conn_send.send_audio(b"\x00\x00" * 160, 16000))
    assert conn_send.is_connected is False
    assert conn_send.end_cause == "media_failed"
    assert broken_ws.closed is True
