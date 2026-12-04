"""Deterministic tests for LV-A4 provider rate-limit pause, Retry-After, and provider_rate_limited (T14, T24)."""

from __future__ import annotations

import asyncio
import email.utils
import io
import json
import urllib.error
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.message import Message
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import aiohttp
import httpx
import pytest
import retell

from fi.alk.harness import call_runner as cr
from fi.alk.harness import hosted_entrypoint as he
from fi.alk.harness import hosted_scheduler as hs
from fi.alk.harness import outbound as ob
from fi.alk.harness.job import (
    AgentConnection,
    ExecutionMode,
    FailureDomain,
    FailureOwner,
    HarnessFailure,
    HarnessJob,
    HarnessStage,
    RepositorySource,
    SourceKind,
    SourceVisibility,
)
from fi.alk.harness.process_runtime import EnvironmentRuntime, RuntimeState
from fi.alk.harness.provider_pause import ProviderPauseGate
from fi.alk.harness.retell_chat_call_runner import (
    RetellChatCallRunner,
    RetellChatError,
    RetellChatWrapper,
)
from fi.alk.harness.usage import failure_domain_for_code
from fi.simulate.artifacts import ArtifactManifest
from fi.simulate.endpoints.retell import RetellCallOriginator
from fi.simulate.endpoints.vapi import VapiCallOriginator, VapiOriginatorStatusError
from fi.simulate.runtime.failures import (
    DEFAULT_PROVIDER_RETRY_AFTER_SECONDS,
    MAX_PROVIDER_RETRY_AFTER_SECONDS,
    FailureStage,
    SimulationFailure,
    parse_retry_after_seconds,
    resolve_provider_retry_after_seconds,
)
from fi.simulate.runtime.report import SimulationReport, SimulationTestCaseResult
from fi.simulate.runtime.run import RunStatus
from fi.simulate.runtime.run import TestCaseStatus as CaseStatus
from fi.simulate.runtime.spec import RuntimeIsolation, RuntimeRequirements
from fi.simulate.simulation.bridge import retell as retell_bridge
from fi.simulate.simulation.bridge import vapi as vapi_bridge
from fi.simulate.simulation.bridge.connector import ConnectorConfig
from fi.simulate.simulation.bridge.retell import (
    RetellWebCallConnector,
    RetellWebCallError,
)
from fi.simulate.simulation.bridge.vapi import (
    VapiWebSocketConnector,
    VapiWebSocketError,
)
from fi.simulate.simulation.engines.livekit import (
    _safe_provider_error_details,
    _web_bridge_start_failure,
)
from fi.simulate.simulation.models import Persona as SimPersona
from fi.simulate.simulation.models import TestCaseResult as SimTestCaseResult


@pytest.fixture(autouse=True)
def _clear_spool_registry() -> Any:
    yield
    ob.OutboundSpool._clear_registry_for_tests()


class ManualPauseClock:
    """Deterministic virtual clock and barrier-backed sleep hook (zero real sleeps)."""

    def __init__(self, start: float = 0.0) -> None:
        self.now = start
        self.recorded_sleeps: list[float] = []
        self._sleep_started = asyncio.Event()
        self._release_gate = asyncio.Event()
        self._auto_advance = False

    def clock(self) -> float:
        return self.now

    def enable_auto_advance(self) -> None:
        self._auto_advance = True
        self._release_gate.set()

    async def sleep(self, seconds: float) -> None:
        self.recorded_sleeps.append(seconds)
        self._sleep_started.set()
        if not self._auto_advance:
            await self._release_gate.wait()
            self._release_gate.clear()
        self.now += seconds

    async def wait_until_sleeping(self) -> None:
        await self._sleep_started.wait()
        self._sleep_started.clear()

    def release_next_sleep(self) -> None:
        self._release_gate.set()


@dataclass
class _FakeSubGoal:
    name: str
    check: Any
    judged: str = ""
    what: str = ""


class _FakeScenario:
    def __init__(
        self,
        scenario_key: str,
        scenario_id: str,
        *,
        sub_goals: list[_FakeSubGoal] | None = None,
        requires_tool_evidence: bool = True,
    ) -> None:
        self.scenario_key = scenario_key
        self.scenario_id = scenario_id
        self.sub_goals = tuple(sub_goals or [_FakeSubGoal("goal", lambda _w, _c: None)])
        self.requires_tool_evidence = requires_tool_evidence

    def setup(self, _world: Any) -> None:
        return None

    def ready(self, _world: Any) -> bool:
        return True


class _FakeWorld:
    def __init__(self, world_index: int) -> None:
        self.world_index = world_index

    def read_only(self) -> "_FakeWorld":
        return self


class _FakeWorldFactory:
    async def create(self, runtime: EnvironmentRuntime, *, rng: Any) -> _FakeWorld:
        del rng
        return _FakeWorld(runtime.world_index)


class _FakeProvisioner:
    def __init__(self, instances: int) -> None:
        self.instances = instances
        self.reset_calls = 0

    async def provision(
        self,
        bundle: Any,
        *,
        source: Path,
        bundle_dir: Path,
        work_directory: Path,
        contract: Any | None = None,
        instances: int = 1,
    ) -> list[EnvironmentRuntime]:
        del bundle, source, bundle_dir, work_directory, contract
        return [
            EnvironmentRuntime(
                runtime_id=f"rt-{index}",
                bundle_digest="sha256:" + "0" * 64,
                world_index=index,
                state=RuntimeState.READY,
                endpoints={},
                metadata={},
            )
            for index in range(instances)
        ]

    async def reset(
        self, runtime: EnvironmentRuntime, *, work_directory: Path
    ) -> EnvironmentRuntime:
        del work_directory
        self.reset_calls += 1
        return runtime

    async def healthy(
        self, runtime: EnvironmentRuntime, *, work_directory: Path
    ) -> bool:
        del work_directory
        return runtime.state is RuntimeState.READY

    async def close(self, *, work_directory: Path) -> None:
        del work_directory


def _make_pool(
    tmp_path: Path, instances: int, outbound: Any
) -> hs.WorldPool:
    return hs.WorldPool(
        _FakeProvisioner(instances),
        bundle=object(),
        source=tmp_path / "source",
        bundle_dir=tmp_path / "bundle",
        work_directory=tmp_path,
        instances=instances,
        outbound=outbound,
    )


class _RecordingOutbound:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []
        self.receipts: list[hs.ResultReceipt] = []

    async def scenario_started(
        self, *, scenario_key: str, world_index: int, scenario_attempt: int
    ) -> None:
        self.events.append(
            (
                "scenario_started",
                {
                    "scenario_key": scenario_key,
                    "world_index": world_index,
                    "scenario_attempt": scenario_attempt,
                },
            )
        )

    async def scenario_grading(self, *, scenario_key: str) -> None:
        self.events.append(("scenario_grading", {"scenario_key": scenario_key}))

    async def scenario_turn(self, payload: dict[str, Any]) -> None:
        self.events.append(("scenario_turn", dict(payload)))

    async def scenario_retried(
        self, *, scenario_key: str, from_world: int, to_world: int, cause: str
    ) -> None:
        self.events.append(
            (
                "scenario_retried",
                {
                    "scenario_key": scenario_key,
                    "from_world": from_world,
                    "to_world": to_world,
                    "cause": cause,
                },
            )
        )

    async def world_unhealthy(self, *, world_index: int, cause: str) -> None:
        self.events.append(
            ("world_unhealthy", {"world_index": world_index, "cause": cause})
        )

    async def provider_paused(
        self,
        *,
        provider: str,
        status_code: int,
        retry_after_s: int,
        queued: int,
    ) -> None:
        self.events.append(
            (
                "provider_paused",
                {
                    "provider": provider,
                    "status_code": status_code,
                    "retry_after_s": retry_after_s,
                    "queued": queued,
                },
            )
        )

    async def provider_resumed(self, *, provider: str) -> None:
        self.events.append(("provider_resumed", {"provider": provider}))

    async def log(self, *, level: str, message: str) -> None:
        self.events.append(("log", {"level": level, "message": message}))

    async def receipt(self, receipt: hs.ResultReceipt) -> None:
        self.receipts.append(receipt)
        event = getattr(self, "_receipt_events", {}).get(receipt.scenario_key)
        if event is not None:
            event.set()


def _success_outcome() -> hs.CallOutcome:
    return hs.CallOutcome(
        calls=(hs.Call(name="lookup", arguments={}),),
        turns=2,
        started_at="2026-12-04T12:00:00.000Z",
        ended_at="2026-12-04T12:00:02.000Z",
        duration_ms=2000,
        evidence_collected=True,
    )


def _voice_job(connector: str) -> HarnessJob:
    config = (
        {"assistant_id": "asst_123", cr.LIVEKIT_URL_CONFIG_KEY: "wss://example.livekit.cloud"}
        if connector == "vapi"
        else {"agent_id": "agent_123", cr.LIVEKIT_URL_CONFIG_KEY: "wss://example.livekit.cloud"}
    )
    return HarnessJob(
        job_id="job-pause-test",
        run_id="run-pause-test",
        execution=ExecutionMode.HOSTED,
        source=RepositorySource(
            kind=SourceKind.GITHUB,
            repository="org/repo",
            visibility=SourceVisibility.PUBLIC,
            commit_sha="a" * 40,
        ),
        agent=AgentConnection(connector=connector, config=config),
        scenario_count=1,
        runtime=RuntimeRequirements(
            isolation=RuntimeIsolation.DEDICATED_VM,
            cpu_units=1,
        ),
    )


class _DummyUploader:
    async def upload_artifact(
        self,
        data: bytes | dict[str, Any] | list[Any],
        *,
        kind: ob.ArtifactKind,
        scenario_key: str | None = None,
    ) -> str:
        del data, kind, scenario_key
        return "sha256:" + "0" * 64


class _RecordingUsageReporter:
    def __init__(self) -> None:
        self.records: list[dict[str, Any]] = []

    def check(self, action: str) -> None:
        del action

    def record(self, **kwargs: Any) -> None:
        self.records.append(kwargs)


# ---------------------------------------------------------------------------
# 1. Retry-After parsing (delta-seconds, HTTP-date, absent/malformed, clamp)
# ---------------------------------------------------------------------------


def test_parse_retry_after_seconds_handles_seconds_http_date_bounds_and_defaults() -> None:
    anchor = datetime(2026, 12, 4, 12, 0, 0, tzinfo=timezone.utc)
    future_date = email.utils.format_datetime(anchor + timedelta(seconds=27), usegmt=True)
    past_date = email.utils.format_datetime(anchor - timedelta(seconds=10), usegmt=True)
    far_future = email.utils.format_datetime(anchor + timedelta(hours=3), usegmt=True)

    assert parse_retry_after_seconds({"Retry-After": "12"}) == 12
    assert parse_retry_after_seconds({"retry-after": "2.2"}) == 3
    assert parse_retry_after_seconds({"RETRY-AFTER": "0"}) == 0
    assert parse_retry_after_seconds({"Retry-After": future_date}, now=anchor) == 27
    assert parse_retry_after_seconds({"Retry-After": past_date}, now=anchor) == 0
    assert (
        parse_retry_after_seconds({"Retry-After": "99999"})
        == MAX_PROVIDER_RETRY_AFTER_SECONDS
    )
    assert (
        parse_retry_after_seconds({"Retry-After": far_future}, now=anchor)
        == MAX_PROVIDER_RETRY_AFTER_SECONDS
    )
    assert parse_retry_after_seconds(None, default_seconds=5) == 5
    assert parse_retry_after_seconds({}, default_seconds=5) == 5
    assert parse_retry_after_seconds({"Retry-After": ""}, default_seconds=5) == 5
    assert parse_retry_after_seconds({"Retry-After": "-5"}, default_seconds=5) == 5
    assert parse_retry_after_seconds({"Retry-After": "not-a-date"}, default_seconds=5) == 5
    assert parse_retry_after_seconds({"Retry-After": "nan"}, default_seconds=5) == 5

    assert (
        resolve_provider_retry_after_seconds(status=429, retry_after_s=None)
        == DEFAULT_PROVIDER_RETRY_AFTER_SECONDS
    )
    assert (
        resolve_provider_retry_after_seconds(status=503, retry_after_s=0)
        == 0
    )
    assert resolve_provider_retry_after_seconds(status=401, retry_after_s=None) is None


# ---------------------------------------------------------------------------
# 2. Vapi & Retell bridges + originators + LiveKit failure translation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("status_code", [429, 503])
@pytest.mark.parametrize(
    ("headers", "expected_retry_after"),
    [
        ({"Retry-After": "18"}, 18),
        ({}, DEFAULT_PROVIDER_RETRY_AFTER_SECONDS),
        ({"Retry-After": "invalid"}, DEFAULT_PROVIDER_RETRY_AFTER_SECONDS),
    ],
)
def test_vapi_websocket_bridge_marks_429_and_503_retryable_with_retry_after(
    monkeypatch: pytest.MonkeyPatch,
    status_code: int,
    headers: dict[str, str],
    expected_retry_after: int,
) -> None:
    class _ThrottleResponse:
        status = status_code

        def __init__(self) -> None:
            self.headers = headers

        async def __aenter__(self) -> "_ThrottleResponse":
            return self

        async def __aexit__(self, *_args: Any) -> None:
            return None

    class _Session:
        closed = False

        def post(self, *_args: Any, **_kwargs: Any) -> _ThrottleResponse:
            return _ThrottleResponse()

        async def close(self) -> None:
            self.closed = True

    monkeypatch.setattr(vapi_bridge.aiohttp, "ClientSession", lambda: _Session())
    connector = VapiWebSocketConnector(
        ConnectorConfig(
            api_key="test-key",
            assistant_id="asst_1",
            api_url="https://api.vapi.ai/call",
        )
    )

    with pytest.raises(VapiWebSocketError) as exc_info:
        asyncio.run(connector.connect())

    error = exc_info.value
    assert isinstance(error, RuntimeError)
    assert error.provider == "vapi"
    assert error.status == status_code
    assert error.retryable is True
    assert error.retry_after_s == expected_retry_after

    outcome = _web_bridge_start_failure(error)
    assert outcome.failure is not None
    assert outcome.failure.retryable is True
    assert outcome.failure.details["provider"] == "vapi"
    assert outcome.failure.details["http_status"] == status_code
    assert outcome.failure.details["retry_after_s"] == expected_retry_after


def test_vapi_websocket_bridge_non_retryable_4xx_is_not_retryable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _BadResponse:
        status = 422
        headers: dict[str, str] = {}

        async def __aenter__(self) -> "_BadResponse":
            return self

        async def __aexit__(self, *_args: Any) -> None:
            return None

    class _Session:
        closed = False

        def post(self, *_args: Any, **_kwargs: Any) -> _BadResponse:
            return _BadResponse()

        async def close(self) -> None:
            self.closed = True

    monkeypatch.setattr(vapi_bridge.aiohttp, "ClientSession", lambda: _Session())
    connector = VapiWebSocketConnector(
        ConnectorConfig(
            api_key="test-key",
            assistant_id="asst_1",
            api_url="https://api.vapi.ai/call",
        )
    )
    with pytest.raises(VapiWebSocketError) as exc_info:
        asyncio.run(connector.connect())

    assert exc_info.value.retryable is False
    assert exc_info.value.retry_after_s is None


def test_vapi_websocket_bridge_handshake_503_carries_retry_after(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _CreatedResponse:
        status = 201
        headers: dict[str, str] = {}

        async def __aenter__(self) -> "_CreatedResponse":
            return self

        async def __aexit__(self, *_args: Any) -> None:
            return None

        async def json(self) -> dict[str, Any]:
            return {
                "id": "call_1",
                "transport": {"websocketCallUrl": "wss://vapi.example/ws"},
            }

    class _Session:
        closed = False

        def post(self, *_args: Any, **_kwargs: Any) -> _CreatedResponse:
            return _CreatedResponse()

        async def ws_connect(self, _url: str) -> Any:
            raise aiohttp.WSServerHandshakeError(
                request_info=SimpleNamespace(real_url="wss://vapi.example/ws"),
                history=(),
                status=503,
                message="Service Unavailable",
                headers={"Retry-After": "14"},
            )

        async def close(self) -> None:
            self.closed = True

    monkeypatch.setattr(vapi_bridge.aiohttp, "ClientSession", lambda: _Session())
    connector = VapiWebSocketConnector(
        ConnectorConfig(
            api_key="test-key",
            assistant_id="asst_1",
            api_url="https://api.vapi.ai/call",
        )
    )
    with pytest.raises(VapiWebSocketError) as exc_info:
        asyncio.run(connector.connect())

    assert exc_info.value.status == 503
    assert exc_info.value.retryable is True
    assert exc_info.value.retry_after_s == 14


@pytest.mark.parametrize("status_code", [429, 503])
@pytest.mark.parametrize("stage", ["create", "session"])
def test_retell_webcall_bridge_parses_retry_after_on_429_and_503(
    monkeypatch: pytest.MonkeyPatch,
    status_code: int,
    stage: str,
) -> None:
    class _FakeResponse:
        def __init__(
            self, status: int, body: dict[str, Any] | None = None, headers: dict[str, str] | None = None
        ) -> None:
            self.status = status
            self._body = body or {}
            self.headers = headers or {}

        async def __aenter__(self) -> "_FakeResponse":
            return self

        async def __aexit__(self, *_args: Any) -> None:
            return None

        async def json(self) -> dict[str, Any]:
            return self._body

    responses = (
        [_FakeResponse(status_code, headers={"Retry-After": "23"})]
        if stage == "create"
        else [
            _FakeResponse(
                201,
                body={"call_id": "call_retell_1", "access_token": "tok_1"},
            ),
            _FakeResponse(status_code, headers={"Retry-After": "23"}),
        ]
    )

    class _FakeHttp:
        def __init__(self, items: list[_FakeResponse]) -> None:
            self._items = iter(items)
            self.closed = False

        def post(self, *_args: Any, **_kwargs: Any) -> _FakeResponse:
            return next(self._items)

        async def close(self) -> None:
            self.closed = True

    class _FakePC:
        connectionState = "new"
        localDescription = SimpleNamespace(sdp="v=0")

        def addTrack(self, _track: Any) -> None:
            return None

        def createDataChannel(self, _name: str) -> Any:
            return SimpleNamespace(on=lambda _event: (lambda fn: fn))

        def on(self, _event: str) -> Any:
            return lambda fn: fn

        async def createOffer(self) -> Any:
            return SimpleNamespace(sdp="v=0", type="offer")

        async def setLocalDescription(self, _desc: Any) -> None:
            return None

        async def close(self) -> None:
            return None

    monkeypatch.setattr(
        retell_bridge.aiohttp, "ClientSession", lambda **_kwargs: _FakeHttp(responses)
    )
    monkeypatch.setattr(retell_bridge, "RTCPeerConnection", lambda *_a, **_k: _FakePC())
    connector = RetellWebCallConnector(
        ConnectorConfig(
            api_key="retell-key",
            assistant_id="agent_1",
            api_url="https://api.retellai.com/v3/create-web-call",
        )
    )

    with pytest.raises(RetellWebCallError) as exc_info:
        asyncio.run(connector.connect())

    error = exc_info.value
    assert error.provider == "retell"
    assert error.status == status_code
    assert error.retryable is True
    assert error.retry_after_s == 23

    outcome = _web_bridge_start_failure(error)
    assert outcome.failure is not None
    assert outcome.failure.retryable is True
    assert outcome.failure.details["provider"] == "retell"
    assert outcome.failure.details["http_status"] == status_code
    assert outcome.failure.details["retry_after_s"] == 23


@pytest.mark.parametrize("status_code", [429, 503])
def test_vapi_and_retell_phone_originators_expose_retryable_and_retry_after(
    status_code: int,
) -> None:
    async def check_vapi() -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.startswith("/assistant/"):
                return httpx.Response(200, json={"monitorPlan": {}})
            if request.url.path.startswith("/phone-number/"):
                return httpx.Response(200, json={"id": "phone_1"})
            return httpx.Response(status_code, headers={"Retry-After": "19"})

        async with httpx.AsyncClient(
            base_url="https://api.vapi.ai", transport=httpx.MockTransport(handler)
        ) as client:
            originator = VapiCallOriginator(
                api_key="vapi-key",
                assistant_id="asst_1",
                phone_number_id="phone_1",
                destination="+12065550100",
                client=client,
            )
            with pytest.raises(VapiOriginatorStatusError) as exc_info:
                await originator.start()
            assert isinstance(exc_info.value, httpx.HTTPStatusError)
            assert exc_info.value.provider == "vapi"
            assert exc_info.value.retryable is True
            assert exc_info.value.retry_after_s == 19
            details = _safe_provider_error_details(
                exc_info.value, operation="vapi_call_start"
            )
            assert details["provider"] == "vapi"
            assert details["http_status"] == status_code
            assert details["retry_after_s"] == 19

    async def check_retell() -> None:
        http_client = httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda _req: httpx.Response(status_code, headers={"Retry-After": "21"})
            )
        )
        originator = RetellCallOriginator(
            api_key="retell-key",
            agent_id="agent_1",
            from_number="+14155550100",
            destination="+12065550100",
            client=http_client,
        )
        with pytest.raises(retell.APIStatusError) as exc_info:
            await originator.start()
        await http_client.aclose()
        assert getattr(exc_info.value, "provider") == "retell"
        assert getattr(exc_info.value, "retryable") is True
        assert getattr(exc_info.value, "retry_after_s") == 21
        details = _safe_provider_error_details(
            exc_info.value, operation="retell_call_start"
        )
        assert details["provider"] == "retell"
        assert details["http_status"] == status_code
        assert details["retry_after_s"] == 21

    asyncio.run(check_vapi())
    asyncio.run(check_retell())


# ---------------------------------------------------------------------------
# 3. CallRunnerImpl & RetellChatCallRunner classification + unbilled domain
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("connector", "status_code", "retry_after_s", "expected_retry_after"),
    [
        ("vapi", 429, 12, 12),
        ("vapi", 503, None, DEFAULT_PROVIDER_RETRY_AFTER_SECONDS),
        ("retell", 429, 9, 9),
        ("retell", 503, 0, 0),
    ],
)
def test_call_runner_translates_retryable_429_and_503_to_provider_rate_limited(
    tmp_path: Path,
    connector: str,
    status_code: int,
    retry_after_s: int | None,
    expected_retry_after: int,
) -> None:
    bundle_dir = tmp_path / "bundle"
    scenario_dir = bundle_dir / "scenarios" / "s1"
    scenario_dir.mkdir(parents=True)
    (scenario_dir / "scenario.json").write_text(
        json.dumps(
            {
                "scenario_key": "s1",
                "instruction": "Ask the agent for help with an order.",
                "persona": {"name": "Caller", "background": "Needs help"},
            }
        ),
        encoding="utf-8",
    )
    usage_reporter = _RecordingUsageReporter()
    secrets = {
        "LIVEKIT_API_KEY": "lk-key",
        "LIVEKIT_API_SECRET": "lk-secret",
        "DEEPGRAM_API_KEY": "dg-key",
        "GEMINI_API_KEY": "gm-key",
        "VAPI_API_KEY": "vapi-key",
        "RETELL_API_KEY": "retell-key",
    }
    context = cr.CallRunnerContext(
        job=_voice_job(connector),
        bundle_dir=bundle_dir,
        work_directory=tmp_path / "work",
        evidence_seam=None,
        target_provider_secret_values=secrets,
        simulator_provider_secret_values=secrets,
        attempt_number=1,
        usage_reporter=usage_reporter,  # type: ignore[arg-type]
    )

    details: dict[str, Any] = {
        "operation": "web_bridge_start",
        "provider": connector,
        "http_status": status_code,
    }
    if retry_after_s is not None:
        details["retry_after_s"] = retry_after_s

    async def fake_place_call(spec: Any, **_kwargs: Any) -> SimulationReport:
        now = datetime(2026, 12, 4, 12, 0, 0, tzinfo=timezone.utc)
        failure = SimulationFailure(
            stage=FailureStage.PREPARING,
            code="web_bridge_start_failed",
            message="Failed to start the provider web bridge",
            retryable=True,
            provider="livekit",
            details=details,
        )
        return SimulationReport(
            run_id=spec.run_id,
            plan_id="plan-1",
            spec_hash="hash-1",
            status=RunStatus.FAILED,
            started_at=now,
            ended_at=now,
            artifacts=ArtifactManifest(run_id=spec.run_id),
            failure=failure,
            test_cases=[
                SimulationTestCaseResult(
                    test_case_id="case-1",
                    status=CaseStatus.FAILED,
                    persona=SimPersona(persona={"name": "Caller"}, situation="Needs help", outcome="Helped"),
                    started_at=now,
                    ended_at=now,
                    failure=failure,
                )
            ],
        )

    runner = cr.CallRunnerImpl(
        _DummyUploader(),
        context,
        place_call=fake_place_call,
        environ={"LIVEKIT_URL": "wss://example.livekit.cloud"},
    )
    assert runner.provider == connector
    runtime = EnvironmentRuntime(
        runtime_id="rt-0",
        bundle_digest="sha256:" + "0" * 64,
        world_index=0,
        state=RuntimeState.READY,
        endpoints={},
        metadata={},
    )
    scenario = _FakeScenario("s1", "id-1")

    with pytest.raises(hs.ProviderRateLimitedError) as exc_info:
        asyncio.run(runner.run(scenario, runtime))

    err = exc_info.value
    assert err.code == hs.PROVIDER_RATE_LIMITED
    assert err.marker == hs.PROVIDER_RATE_LIMITED
    assert err.provider == connector
    assert err.status_code == status_code
    assert err.retry_after_s == expected_retry_after
    assert len(usage_reporter.records) == 1
    assert usage_reporter.records[0]["outcome"] == "failed"
    assert usage_reporter.records[0]["failure_domain"] is FailureDomain.CONNECTIVITY


def test_call_runner_honours_retryable_false_even_on_429(tmp_path: Path) -> None:
    bundle_dir = tmp_path / "bundle"
    scenario_dir = bundle_dir / "scenarios" / "s1"
    scenario_dir.mkdir(parents=True)
    (scenario_dir / "scenario.json").write_text(
        json.dumps(
            {
                "scenario_key": "s1",
                "instruction": "Ask the agent for help with an order.",
                "persona": {"name": "Caller", "background": "Needs help"},
            }
        ),
        encoding="utf-8",
    )
    secrets = {
        "LIVEKIT_API_KEY": "lk-key",
        "LIVEKIT_API_SECRET": "lk-secret",
        "DEEPGRAM_API_KEY": "dg-key",
        "GEMINI_API_KEY": "gm-key",
        "VAPI_API_KEY": "vapi-key",
    }
    context = cr.CallRunnerContext(
        job=_voice_job("vapi"),
        bundle_dir=bundle_dir,
        work_directory=tmp_path / "work",
        evidence_seam=None,
        target_provider_secret_values=secrets,
        simulator_provider_secret_values=secrets,
        attempt_number=1,
    )

    async def fake_place_call(spec: Any, **_kwargs: Any) -> SimulationReport:
        now = datetime(2026, 12, 4, 12, 0, 0, tzinfo=timezone.utc)
        failure = SimulationFailure(
            stage=FailureStage.PREPARING,
            code="web_bridge_start_failed",
            message="Hard account limit",
            retryable=False,
            provider="livekit",
            details={
                "operation": "web_bridge_start",
                "provider": "vapi",
                "http_status": 429,
            },
        )
        return SimulationReport(
            run_id=spec.run_id,
            plan_id="plan-1",
            spec_hash="hash-1",
            status=RunStatus.FAILED,
            started_at=now,
            ended_at=now,
            artifacts=ArtifactManifest(run_id=spec.run_id),
            failure=failure,
            test_cases=[
                SimulationTestCaseResult(
                    test_case_id="case-1",
                    status=CaseStatus.FAILED,
                    persona=SimPersona(persona={"name": "Caller"}, situation="Needs help", outcome="Helped"),
                    started_at=now,
                    ended_at=now,
                    failure=failure,
                )
            ],
        )

    runner = cr.CallRunnerImpl(
        _DummyUploader(),
        context,
        place_call=fake_place_call,
        environ={"LIVEKIT_URL": "wss://example.livekit.cloud"},
    )
    runtime = EnvironmentRuntime(
        runtime_id="rt-0",
        bundle_digest="sha256:" + "0" * 64,
        world_index=0,
        state=RuntimeState.READY,
        endpoints={},
        metadata={},
    )
    with pytest.raises(hs.CallAborted) as exc_info:
        asyncio.run(runner.run(_FakeScenario("s1", "id-1"), runtime))
    assert not isinstance(exc_info.value, hs.ProviderRateLimitedError)
    assert exc_info.value.code == "call_failed"
    assert "voice_call_not_completed" in str(exc_info.value)


def test_retell_chat_wrapper_and_runner_surface_provider_rate_limited(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    headers = Message()
    headers["Retry-After"] = "17"

    def raise_429(*_args: Any, **_kwargs: Any) -> Any:
        raise urllib.error.HTTPError(
            url="https://api.retellai.com/create-chat",
            code=429,
            msg="Too Many Requests",
            hdrs=headers,
            fp=io.BytesIO(b"rate limited"),
        )

    monkeypatch.setattr(urllib.request, "urlopen", raise_429)
    wrapper = RetellChatWrapper(api_key="retell-key", agent_id="agent_1")
    with pytest.raises(RetellChatError) as exc_info:
        wrapper._request("POST", "/create-chat", {"agent_id": "agent_1"})
    assert exc_info.value.status == 429
    assert exc_info.value.retryable is True
    assert exc_info.value.retry_after_s == 17

    bundle_dir = tmp_path / "bundle"
    scenario_dir = bundle_dir / "scenarios" / "s1"
    scenario_dir.mkdir(parents=True)
    (bundle_dir / "contract.json").write_text(
        json.dumps(
            {
                "name": "agent",
                "summary": "help",
                "modality": "text",
                "tools": [],
                "policies": [],
            }
        ),
        encoding="utf-8",
    )
    (scenario_dir / "scenario.json").write_text(
        json.dumps(
            {
                "scenario_key": "s1",
                "persona": {"name": "Caller", "background": "Needs help"},
                "goal": "Get help",
            }
        ),
        encoding="utf-8",
    )
    usage_reporter = _RecordingUsageReporter()
    context = cr.CallRunnerContext(
        job=HarnessJob(
            job_id="job-retell-chat",
            run_id="run-retell-chat",
            execution=ExecutionMode.HOSTED,
            source=RepositorySource(
                kind=SourceKind.GITHUB,
                repository="org/repo",
                visibility=SourceVisibility.PUBLIC,
                commit_sha="a" * 40,
            ),
            agent=AgentConnection(connector="retell_chat", config={"agent_id": "agent_1"}),
            scenario_count=1,
            runtime=RuntimeRequirements(
                isolation=RuntimeIsolation.DEDICATED_VM, cpu_units=1
            ),
        ),
        bundle_dir=bundle_dir,
        work_directory=tmp_path / "work",
        evidence_seam=None,
        target_provider_secret_values={"RETELL_API_KEY": "retell-key"},
        attempt_number=1,
        usage_reporter=usage_reporter,  # type: ignore[arg-type]
    )

    async def fail_conversation(*_args: Any, **_kwargs: Any) -> Any:
        raise RetellChatError("retell_chat_api_error: POST returned HTTP 429", status=429, retry_after_s=17)

    monkeypatch.setattr(
        "fi.alk.harness.retell_chat_call_runner._drive_conversation", fail_conversation
    )
    runner = RetellChatCallRunner(_DummyUploader(), context)
    assert runner.provider == "retell"
    runtime = EnvironmentRuntime(
        runtime_id="rt-0",
        bundle_digest="sha256:" + "0" * 64,
        world_index=0,
        state=RuntimeState.READY,
        endpoints={},
        metadata={"observation_mode": "native"},
    )
    with pytest.raises(hs.ProviderRateLimitedError) as runner_exc:
        asyncio.run(runner.run(_FakeScenario("s1", "id-1"), runtime))
    assert runner_exc.value.provider == "retell"
    assert runner_exc.value.status_code == 429
    assert runner_exc.value.retry_after_s == 17
    assert usage_reporter.records[0]["failure_domain"] is FailureDomain.CONNECTIVITY


# ---------------------------------------------------------------------------
# 4. Scheduler pause gate: T14 & T24 (Vapi & Retell, 429 & 503, zero real sleeps)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("provider_name", "status_code", "retry_after_s"),
    [
        ("vapi", 429, 15),
        ("vapi", 503, 8),
        ("retell", 429, 20),
        ("retell", 503, 12),
    ],
)
def test_scheduler_pauses_holds_queued_calls_honours_retry_after_and_resumes(
    tmp_path: Path,
    provider_name: str,
    status_code: int,
    retry_after_s: int,
) -> None:
    async def run_scenario() -> None:
        clock = ManualPauseClock()
        outbound = _RecordingOutbound()
        pool = _make_pool(tmp_path, 1, outbound)
        await pool.start()

        dispatched: list[tuple[str, float]] = []
        failed_once = False

        class ThrottledRunner:
            provider = provider_name

            async def run(
                self, scenario: _FakeScenario, runtime: EnvironmentRuntime
            ) -> hs.CallOutcome:
                nonlocal failed_once
                del runtime
                dispatched.append((scenario.scenario_key, clock.clock()))
                if scenario.scenario_key == "s1" and not failed_once:
                    failed_once = True
                    raise hs.ProviderRateLimitedError(
                        f"{provider_name} returned {status_code}",
                        provider=provider_name,
                        status_code=status_code,  # type: ignore[arg-type]
                        retry_after_s=retry_after_s,
                    )
                return _success_outcome()

        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=_FakeWorldFactory(),
            call_runner=ThrottledRunner(),
            outbound=outbound,
            job_seed=1,
            monotonic_clock=clock.clock,
            pause_sleep=clock.sleep,
        )
        scenarios = [
            _FakeScenario("s1", "id-1"),
            _FakeScenario("s2", "id-2"),
            _FakeScenario("s3", "id-3"),
        ]
        run_task = asyncio.create_task(scheduler.run(scenarios))

        # Wait until the provider pause timer enters sleep.
        await clock.wait_until_sleeping()
        # Let other queued tasks cycle once to prove they hold without dispatching.
        await asyncio.sleep(0)
        await asyncio.sleep(0)

        paused_events = [p for kind, p in outbound.events if kind == "provider_paused"]
        assert paused_events == [
            {
                "provider": provider_name,
                "status_code": status_code,
                "retry_after_s": retry_after_s,
                "queued": 3,
            }
        ]
        assert [p for kind, p in outbound.events if kind == "provider_resumed"] == []
        # Only s1 attempted before the pause; queued s2 and s3 were held, not failed or started.
        assert dispatched == [("s1", 0.0)]
        started_during_pause = [
            p["scenario_key"] for kind, p in outbound.events if kind == "scenario_started"
        ]
        assert started_during_pause == ["s1"]
        assert clock.recorded_sleeps == [float(retry_after_s)]

        # Release the pause (advances virtual clock by retry_after_s).
        clock.release_next_sleep()
        result = await asyncio.wait_for(run_task, timeout=5.0)
        await pool.close()

        assert result.aborted is None
        assert [r.status for r in result.receipts] == ["passed", "passed", "passed"]
        assert result.receipts[0].scenario_attempt == 2
        assert result.receipts[1].scenario_attempt == 1
        assert result.receipts[2].scenario_attempt == 1
        assert [p for kind, p in outbound.events if kind == "world_unhealthy"] == []

        event_kinds = [kind for kind, _ in outbound.events]
        paused_idx = event_kinds.index("provider_paused")
        resumed_idx = event_kinds.index("provider_resumed")
        assert resumed_idx > paused_idx
        assert [p for kind, p in outbound.events if kind == "provider_resumed"] == [
            {"provider": provider_name}
        ]
        # Every post-pause call dispatched only at/after Retry-After elapsed.
        post_pause_times = [ts for _key, ts in dispatched[1:]]
        assert len(post_pause_times) == 3
        assert all(ts >= float(retry_after_s) for ts in post_pause_times)

    asyncio.run(run_scenario())


def test_inflight_call_finishes_during_pause_while_queued_calls_hold(
    tmp_path: Path,
) -> None:
    async def run_scenario() -> None:
        clock = ManualPauseClock()
        outbound = _RecordingOutbound()
        pool = _make_pool(tmp_path, 2, outbound)
        await pool.start()

        s2_entered = asyncio.Event()
        s2_finish = asyncio.Event()
        s1_failed = False
        started_calls: list[str] = []

        class ConcurrentRunner:
            provider = "vapi"

            async def run(
                self, scenario: _FakeScenario, runtime: EnvironmentRuntime
            ) -> hs.CallOutcome:
                nonlocal s1_failed
                del runtime
                started_calls.append(scenario.scenario_key)
                if scenario.scenario_key == "s2":
                    s2_entered.set()
                    await s2_finish.wait()
                    return _success_outcome()
                if scenario.scenario_key == "s1" and not s1_failed:
                    await s2_entered.wait()
                    s1_failed = True
                    raise hs.ProviderRateLimitedError(
                        "vapi 429",
                        provider="vapi",
                        status_code=429,
                        retry_after_s=30,
                    )
                return _success_outcome()

        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=_FakeWorldFactory(),
            call_runner=ConcurrentRunner(),
            outbound=outbound,
            job_seed=1,
            monotonic_clock=clock.clock,
            pause_sleep=clock.sleep,
        )
        scenarios = [_FakeScenario(f"s{i}", f"id-{i}") for i in range(1, 5)]
        run_task = asyncio.create_task(scheduler.run(scenarios))

        await clock.wait_until_sleeping()
        # s1 retrying + s3 + s4 queued = 3; s2 is in-flight (NOT counted as queued).
        paused_events = [p for kind, p in outbound.events if kind == "provider_paused"]
        assert paused_events == [
            {"provider": "vapi", "status_code": 429, "retry_after_s": 30, "queued": 3}
        ]

        # Complete in-flight s2 while still paused; s3 and s4 must stay held.
        s2_receipt_done = asyncio.Event()
        outbound._receipt_events = {"s2": s2_receipt_done}
        s2_finish.set()
        await asyncio.wait_for(s2_receipt_done.wait(), timeout=5.0)
        await asyncio.sleep(0)
        assert [r.scenario_key for r in outbound.receipts] == ["s2"]
        assert "s3" not in started_calls
        assert "s4" not in started_calls

        clock.release_next_sleep()
        result = await asyncio.wait_for(run_task, timeout=5.0)
        await pool.close()

        assert [r.status for r in result.receipts] == ["passed"] * 4
        assert [p for kind, p in outbound.events if kind == "provider_resumed"] == [
            {"provider": "vapi"}
        ]

    asyncio.run(run_scenario())


def test_cancellation_interrupts_provider_pause_promptly_without_resume_event(
    tmp_path: Path,
) -> None:
    async def run_scenario() -> None:
        clock = ManualPauseClock()
        outbound = _RecordingOutbound()
        pool = _make_pool(tmp_path, 1, outbound)
        await pool.start()
        canceled = False
        dispatched: list[str] = []

        class RateLimitedRunner:
            provider = "vapi"

            async def run(
                self, scenario: _FakeScenario, runtime: EnvironmentRuntime
            ) -> hs.CallOutcome:
                del runtime
                dispatched.append(scenario.scenario_key)
                raise hs.ProviderRateLimitedError(
                    "vapi 429",
                    provider="vapi",
                    status_code=429,
                    retry_after_s=300,
                )

        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=_FakeWorldFactory(),
            call_runner=RateLimitedRunner(),
            outbound=outbound,
            job_seed=1,
            cancel_requested=lambda: canceled,
            monotonic_clock=clock.clock,
            pause_sleep=clock.sleep,
        )
        scenarios = [
            _FakeScenario("s1", "id-1"),
            _FakeScenario("s2", "id-2"),
            _FakeScenario("s3", "id-3"),
        ]
        run_task = asyncio.create_task(scheduler.run(scenarios))

        # Wait until the 300s pause sleep starts, then cancel WITHOUT releasing sleep!
        await clock.wait_until_sleeping()
        canceled = True
        scheduler.notify_cancel()

        result = await asyncio.wait_for(run_task, timeout=5.0)
        await pool.close()

        # Clock never advanced 300s; stop woke immediately.
        assert clock.clock() == 0.0
        assert dispatched == ["s1"]
        assert [p for kind, p in outbound.events if kind == "provider_paused"] == [
            {"provider": "vapi", "status_code": 429, "retry_after_s": 300, "queued": 3}
        ]
        # Calls did not resume, so provider_resumed must NOT be emitted.
        assert [p for kind, p in outbound.events if kind == "provider_resumed"] == []
        # s1 already ran attempt 1 -> errored with provider_rate_limited/connectivity; s2 & s3 skipped.
        assert result.receipts[0].status == "errored"
        assert result.receipts[0].scenario_attempt == 1
        assert result.receipts[0].failure is not None
        assert result.receipts[0].failure.code == "provider_rate_limited"
        assert result.receipts[0].failure.domain == FailureDomain.CONNECTIVITY.value
        assert [r.status for r in result.receipts[1:]] == ["skipped", "skipped"]

    asyncio.run(run_scenario())


def test_retry_exhaustion_maps_to_unbilled_platform_owned_connectivity_domain(
    tmp_path: Path,
) -> None:
    async def run_scenario() -> None:
        clock = ManualPauseClock()
        clock.enable_auto_advance()
        outbound = _RecordingOutbound()
        pool = _make_pool(tmp_path, 1, outbound)
        await pool.start()

        attempts_by_key: dict[str, int] = {}

        class ExhaustingRunner:
            provider = "retell"

            async def run(
                self, scenario: _FakeScenario, runtime: EnvironmentRuntime
            ) -> hs.CallOutcome:
                del runtime
                attempts_by_key[scenario.scenario_key] = (
                    attempts_by_key.get(scenario.scenario_key, 0) + 1
                )
                if scenario.scenario_key == "s1":
                    raise hs.ProviderRateLimitedError(
                        "retell 429 persisted",
                        provider="retell",
                        status_code=429,
                        retry_after_s=10,
                    )
                return _success_outcome()

        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=_FakeWorldFactory(),
            call_runner=ExhaustingRunner(),
            outbound=outbound,
            job_seed=1,
            monotonic_clock=clock.clock,
            pause_sleep=clock.sleep,
        )
        scenarios = [_FakeScenario("s1", "id-1"), _FakeScenario("s2", "id-2")]
        result = await asyncio.wait_for(scheduler.run(scenarios), timeout=5.0)
        await pool.close()

        assert attempts_by_key == {"s1": 2, "s2": 1}
        s1_receipt, s2_receipt = result.receipts
        assert s1_receipt.status == "errored"
        assert s1_receipt.scenario_attempt == 2
        assert s1_receipt.failure is not None
        assert s1_receipt.failure.code == "provider_rate_limited"
        assert s1_receipt.failure.domain == FailureDomain.CONNECTIVITY.value

        # Verify platform-owned (not agent) and unbilled domain mapping.
        harness_failure = HarnessFailure(
            domain=FailureDomain(s1_receipt.failure.domain),
            stage=HarnessStage.RUNNING,
            code=s1_receipt.failure.code,
            message=s1_receipt.failure.message,
            retryable=True,
        )
        assert harness_failure.owner is FailureOwner.FUTUREAGI
        assert failure_domain_for_code("provider_rate_limited") is FailureDomain.CONNECTIVITY

        # s2 was held cleanly after s1's attempt 2 throttle and then succeeded!
        assert s2_receipt.status == "passed"
        assert s2_receipt.scenario_attempt == 1
        assert clock.recorded_sleeps == [10.0, 10.0]

    asyncio.run(run_scenario())


def test_last_scenario_exhausted_cancels_unused_cooldown_on_run_completion(
    tmp_path: Path,
) -> None:
    async def run_scenario() -> None:
        clock = ManualPauseClock()
        outbound = _RecordingOutbound()
        pool = _make_pool(tmp_path, 1, outbound)
        await pool.start()

        class Always429Runner:
            provider = "vapi"

            async def run(
                self, scenario: _FakeScenario, runtime: EnvironmentRuntime
            ) -> hs.CallOutcome:
                del scenario, runtime
                raise hs.ProviderRateLimitedError(
                    "vapi 429",
                    provider="vapi",
                    status_code=429,
                    retry_after_s=15,
                )

        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=_FakeWorldFactory(),
            call_runner=Always429Runner(),
            outbound=outbound,
            job_seed=1,
            monotonic_clock=clock.clock,
            pause_sleep=clock.sleep,
        )
        run_task = asyncio.create_task(scheduler.run([_FakeScenario("s1", "id-1")]))
        # Release only attempt 1's 15s pause; attempt 2 registers a cooldown timer
        # that run completion cancels cleanly without blocking or advancing the clock.
        await clock.wait_until_sleeping()
        clock.release_next_sleep()

        result = await asyncio.wait_for(run_task, timeout=5.0)
        await pool.close()

        assert result.receipts[0].status == "errored"
        assert result.receipts[0].scenario_attempt == 2
        assert result.receipts[0].failure is not None
        assert result.receipts[0].failure.code == "provider_rate_limited"
        assert result.receipts[0].failure.domain == FailureDomain.CONNECTIVITY.value
        assert clock.clock() == 15.0
        assert [p for kind, p in outbound.events if kind == "provider_paused"] == [
            {"provider": "vapi", "status_code": 429, "retry_after_s": 15, "queued": 1},
            {"provider": "vapi", "status_code": 429, "retry_after_s": 15, "queued": 0},
        ]
        assert [p for kind, p in outbound.events if kind == "provider_resumed"] == [
            {"provider": "vapi"}
        ]

    asyncio.run(run_scenario())


def test_exhaustion_cooldown_retained_when_all_remaining_calls_in_flight(
    tmp_path: Path,
) -> None:
    async def run_scenario() -> None:
        clock = ManualPauseClock()
        outbound = _RecordingOutbound()
        pool = _make_pool(tmp_path, 3, outbound)
        await pool.start()

        s2_in_flight = asyncio.Event()
        s1_exhausted = asyncio.Event()
        release_s2_attempt_1 = asyncio.Event()
        dispatched: list[tuple[str, int, float]] = []
        attempts: dict[str, int] = {}

        class TwoCallRunner:
            provider = "vapi"

            async def run(
                self, scenario: _FakeScenario, runtime: EnvironmentRuntime
            ) -> hs.CallOutcome:
                del runtime
                attempt_num = attempts.get(scenario.scenario_key, 0) + 1
                attempts[scenario.scenario_key] = attempt_num
                dispatched.append((scenario.scenario_key, attempt_num, clock.clock()))

                if scenario.scenario_key == "s1":
                    await s2_in_flight.wait()
                    if attempt_num == 1:
                        raise hs.ProviderRateLimitedError(
                            "vapi 429 attempt 1",
                            provider="vapi",
                            status_code=429,
                            retry_after_s=5,
                        )
                    raise hs.ProviderRateLimitedError(
                        "vapi 429 attempt 2 exhausted",
                        provider="vapi",
                        status_code=429,
                        retry_after_s=300,
                    )

                if attempt_num == 1:
                    s2_in_flight.set()
                    await release_s2_attempt_1.wait()
                    raise hs.ProviderRateLimitedError(
                        "vapi 429 shorter retry-after",
                        provider="vapi",
                        status_code=429,
                        retry_after_s=5,
                    )
                return _success_outcome()

        orig_receipt = outbound.receipt

        async def track_receipt(receipt: hs.ResultReceipt) -> None:
            await orig_receipt(receipt)
            if receipt.scenario_key == "s1":
                s1_exhausted.set()

        outbound.receipt = track_receipt  # type: ignore[method-assign]

        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=_FakeWorldFactory(),
            call_runner=TwoCallRunner(),
            outbound=outbound,
            job_seed=1,
            monotonic_clock=clock.clock,
            pause_sleep=clock.sleep,
        )
        run_task = asyncio.create_task(
            scheduler.run([_FakeScenario("s1", "id-1"), _FakeScenario("s2", "id-2")])
        )

        # s1 attempt 1 fails with Retry-After=5 while s2 is in flight; advance 5s to start s1 attempt 2.
        await clock.wait_until_sleeping()
        assert clock.recorded_sleeps == [5.0]
        clock.release_next_sleep()

        # s1 attempt 2 exhausts with Retry-After=300 while s2 is STILL in flight (0 queued!).
        await asyncio.wait_for(s1_exhausted.wait(), timeout=5.0)
        await clock.wait_until_sleeping()
        assert clock.recorded_sleeps == [5.0, 300.0]

        # Advance 2s while s2 finishes attempt 1 and gets a shorter 5s Retry-After (until=12 < 305).
        clock.now = 7.0
        release_s2_attempt_1.set()
        for _ in range(10):
            await asyncio.sleep(0)

        # s2 must NOT dispatch early — it must stay held behind s1's 300s cooldown!
        assert [entry for entry in dispatched if entry[0] == "s2"] == [("s2", 1, 0.0)]
        assert clock.recorded_sleeps == [5.0, 300.0]

        # Releasing the 300s pause timer advances virtual time past 305.0 and unblocks s2 attempt 2.
        clock.release_next_sleep()
        result = await asyncio.wait_for(run_task, timeout=5.0)
        await pool.close()

        s1_receipt, s2_receipt = result.receipts
        assert s1_receipt.status == "errored"
        assert s1_receipt.scenario_attempt == 2
        assert s1_receipt.failure is not None
        assert s1_receipt.failure.code == "provider_rate_limited"
        assert s1_receipt.failure.domain == FailureDomain.CONNECTIVITY.value
        assert s2_receipt.status == "passed"
        assert s2_receipt.scenario_attempt == 2
        s2_dispatches = [entry for entry in dispatched if entry[0] == "s2"]
        assert len(s2_dispatches) == 2
        assert s2_dispatches[1][2] >= 305.0

    asyncio.run(run_scenario())


def test_pause_gate_coalesces_shorter_and_extends_longer_concurrent_429s() -> None:
    async def run_gate() -> None:
        clock = ManualPauseClock()
        events: list[tuple[str, dict[str, Any]]] = []

        async def on_paused(
            provider: str, status_code: int, retry_after_s: int, queued: int
        ) -> None:
            events.append(
                (
                    "provider_paused",
                    {
                        "provider": provider,
                        "status_code": status_code,
                        "retry_after_s": retry_after_s,
                        "queued": queued,
                    },
                )
            )

        async def on_resumed(provider: str) -> None:
            events.append(("provider_resumed", {"provider": provider}))

        gate = ProviderPauseGate(
            on_paused=on_paused,
            on_resumed=on_resumed,
            should_stop=lambda: False,
            monotonic_clock=clock.clock,
            sleep=clock.sleep,
        )

        # Initial pause: 10s
        await gate.trigger_pause(
            provider="vapi", status_code=429, retry_after_s=10, queued=2
        )
        await clock.wait_until_sleeping()
        assert gate.is_paused("vapi") is True
        assert gate.is_paused("retell") is False

        # Shorter concurrent 429 (5s <= 10s): coalesced, no duplicate event!
        await gate.trigger_pause(
            provider="vapi", status_code=429, retry_after_s=5, queued=3
        )
        assert len(events) == 1

        # Longer concurrent 503 (25s > 10s): extends deadline and emits updated event!
        await gate.trigger_pause(
            provider="vapi", status_code=503, retry_after_s=25, queued=3
        )
        assert len(events) == 2
        assert events[1] == (
            "provider_paused",
            {"provider": "vapi", "status_code": 503, "retry_after_s": 25, "queued": 3},
        )

        # Release first 10s sleep -> timer sees remaining 15s and sleeps 15s more!
        waiter = asyncio.create_task(gate.wait_if_paused("vapi"))
        clock.release_next_sleep()
        await clock.wait_until_sleeping()
        assert not waiter.done()
        assert clock.recorded_sleeps == [10.0, 15.0]

        # Release remaining 15s sleep -> single provider_resumed emitted and waiter unblocks!
        clock.release_next_sleep()
        assert await asyncio.wait_for(waiter, timeout=5.0) is True
        assert clock.clock() == 25.0
        assert [e for e in events if e[0] == "provider_resumed"] == [
            ("provider_resumed", {"provider": "vapi"})
        ]
        await gate.close()

    asyncio.run(run_gate())


# ---------------------------------------------------------------------------
# 5. OutboundAdapter immediate flush for provider_paused & provider_resumed
# ---------------------------------------------------------------------------


def test_outbound_adapter_flushes_provider_paused_and_resumed_immediately(
    tmp_path: Path,
) -> None:
    class _RecordingTransport:
        def __init__(self) -> None:
            self.batches: list[list[dict[str, Any]]] = []

        def request(
            self,
            method: str,
            url: str,
            *,
            headers: dict[str, str],
            data: bytes | Any = None,
            timeout: float = 30.0,
        ) -> ob.TransportResponse:
            del method, url, headers, timeout
            decoded = json.loads(data.decode("utf-8"))
            events = decoded["events"]
            self.batches.append(events)
            return ob.TransportResponse(
                status_code=200,
                body={
                    "acked_through_sequence": max(event["sequence"] for event in events),
                    "rejected": [],
                },
                headers={},
            )

    transport = _RecordingTransport()
    capabilities = ob.HostedCapabilities(
        schema_version=ob.CAPABILITIES_SCHEMA_VERSION,
        job_id="job-1",
        attempt_id="attempt-1",
        attempt_number=1,
        fence="fence-1",
        expires_at=datetime(2099, 1, 1, tzinfo=timezone.utc),
        token="secret-token",
        endpoints=ob.HostedEndpoints(
            events="https://platform.example/attempts/attempt-1/events/",
            results="https://platform.example/attempts/attempt-1/results/",
            artifacts="https://platform.example/attempts/attempt-1/artifacts/",
            scenarios="https://platform.example/attempts/attempt-1/scenarios/",
        ),
    )
    channel_state = ob.ChannelState()
    retry_policy = ob.RetryPolicy(
        max_attempts=2, initial_backoff_seconds=0.0, max_backoff_seconds=0.0
    )
    spool = ob.OutboundSpool(tmp_path / "spool", "events", sequenced=True)
    events_client = ob.EventsClient(
        capabilities,
        spool,
        transport,
        retry_policy=retry_policy,
        sleep=lambda _seconds: None,
        now=lambda: 0.0,
        channel_state=channel_state,
    )
    results_client = ob.ResultsClient(
        capabilities,
        transport,
        retry_policy=retry_policy,
        sleep=lambda _seconds: None,
        channel_state=channel_state,
    )
    artifacts_client = ob.ArtifactsClient(
        capabilities,
        transport,
        retry_policy=retry_policy,
        sleep=lambda _seconds: None,
        channel_state=channel_state,
    )
    adapter = he.OutboundAdapter(
        capabilities,
        events_spool=spool,
        events_client=events_client,
        results_client=results_client,
        artifacts_client=artifacts_client,
        channel_state=channel_state,
        clock=lambda: datetime(2026, 12, 4, 12, 0, 0, tzinfo=timezone.utc),
        monotonic_clock=lambda: 0.0,
        heartbeat_interval_seconds=None,
        flush_interval_seconds=None,
    )

    async def emit_both() -> None:
        await adapter.provider_paused(
            provider="vapi", status_code=429, retry_after_s=30, queued=4
        )
        assert len(transport.batches) == 1
        assert transport.batches[0][0]["type"] == "provider_paused"
        assert transport.batches[0][0]["payload"] == {
            "provider": "vapi",
            "status_code": 429,
            "retry_after_s": 30,
            "queued": 4,
        }

        await adapter.provider_resumed(provider="vapi")
        assert len(transport.batches) == 2
        assert transport.batches[1][0]["type"] == "provider_resumed"
        assert transport.batches[1][0]["payload"] == {"provider": "vapi"}

    asyncio.run(emit_both())


# ---------------------------------------------------------------------------
# 6. Early throttle signaling before cleanup, metering, or artifact delivery
# ---------------------------------------------------------------------------


def _retell_chat_job(job_id: str, scenario_count: int) -> HarnessJob:
    return HarnessJob(
        job_id=job_id,
        run_id=f"run-{job_id}",
        execution=ExecutionMode.HOSTED,
        source=RepositorySource(
            kind=SourceKind.GITHUB,
            repository="org/repo",
            visibility=SourceVisibility.PUBLIC,
            commit_sha="a" * 40,
        ),
        agent=AgentConnection(connector="retell_chat", config={"agent_id": "agent_1"}),
        scenario_count=scenario_count,
        runtime=RuntimeRequirements(
            isolation=RuntimeIsolation.DEDICATED_VM, cpu_units=1
        ),
    )


class _NativeRetellProvisioner(_FakeProvisioner):
    async def provision(
        self,
        bundle: Any,
        *,
        source: Path,
        bundle_dir: Path,
        work_directory: Path,
        contract: Any | None = None,
        instances: int = 1,
    ) -> list[EnvironmentRuntime]:
        runtimes = await super().provision(
            bundle,
            source=source,
            bundle_dir=bundle_dir,
            work_directory=work_directory,
            contract=contract,
            instances=instances,
        )
        return [
            runtime.model_copy(update={"metadata": {"observation_mode": "native"}})
            for runtime in runtimes
        ]


def _write_retell_bundle(bundle_dir: Path, keys: tuple[str, ...]) -> None:
    bundle_dir.mkdir(parents=True, exist_ok=True)
    (bundle_dir / "contract.json").write_text(
        json.dumps(
            {
                "name": "agent",
                "summary": "help",
                "modality": "text",
                "tools": [],
                "policies": [],
            }
        ),
        encoding="utf-8",
    )
    for key in keys:
        scenario_dir = bundle_dir / "scenarios" / key
        scenario_dir.mkdir(parents=True, exist_ok=True)
        (scenario_dir / "scenario.json").write_text(
            json.dumps(
                {
                    "scenario_key": key,
                    "persona": {"name": "Caller", "background": "Needs help"},
                    "goal": "Get help",
                }
            ),
            encoding="utf-8",
        )


def test_retell_chat_signals_pause_before_cleanup_barrier(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundle_dir = tmp_path / "bundle"
    _write_retell_bundle(bundle_dir, ("s1", "s2", "s3"))
    usage_reporter = _RecordingUsageReporter()
    context = cr.CallRunnerContext(
        job=_retell_chat_job("job-retell-barrier", 3),
        bundle_dir=bundle_dir,
        work_directory=tmp_path / "work",
        evidence_seam=None,
        target_provider_secret_values={"RETELL_API_KEY": "retell-secret"},
        attempt_number=1,
        usage_reporter=usage_reporter,  # type: ignore[arg-type]
    )

    async def run_scenario() -> None:
        from fi.alk.harness.run.conversation import Exchange, Transcript

        clock = ManualPauseClock()
        outbound = _RecordingOutbound()
        pool = hs.WorldPool(
            _NativeRetellProvisioner(2),
            bundle=object(),
            source=tmp_path / "source",
            bundle_dir=bundle_dir,
            work_directory=tmp_path,
            instances=2,
            outbound=outbound,
        )
        await pool.start()

        s1_in_cleanup = asyncio.Event()
        release_s1_cleanup = asyncio.Event()
        s2_in_flight = asyncio.Event()
        release_s2 = asyncio.Event()
        s2_finished = asyncio.Event()
        dispatched: list[str] = []
        s1_failed_once = False

        async def fake_drive(target: Any, *_args: Any, **_kwargs: Any) -> Transcript:
            nonlocal s1_failed_once
            key = target._scenario_key
            dispatched.append(key)
            if key == "s1" and not s1_failed_once:
                await s2_in_flight.wait()
                s1_failed_once = True
                target._wrapper._chat_id = "chat-s1"
                raise RetellChatError(
                    "retell_chat_api_error: POST returned HTTP 429",
                    status=429,
                    retry_after_s=30,
                )
            if key == "s2":
                s2_in_flight.set()
                await release_s2.wait()
            return Transcript(exchanges=[Exchange(speaker="caller", text="hi"), Exchange(speaker="agent", text="done")])

        async def fake_aclose(self: RetellChatWrapper) -> None:
            if self._chat_id == "chat-s1":
                self._chat_id = None
                s1_in_cleanup.set()
                await release_s1_cleanup.wait()

        orig_receipt = outbound.receipt

        async def track_receipt(receipt: hs.ResultReceipt) -> None:
            await orig_receipt(receipt)
            if receipt.scenario_key == "s2":
                s2_finished.set()

        outbound.receipt = track_receipt  # type: ignore[method-assign]
        monkeypatch.setattr(
            "fi.alk.harness.retell_chat_call_runner._drive_conversation", fake_drive
        )
        monkeypatch.setattr(RetellChatWrapper, "aclose", fake_aclose)

        runner = RetellChatCallRunner(_DummyUploader(), context)
        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=_FakeWorldFactory(),
            call_runner=runner,
            outbound=outbound,
            job_seed=1,
            monotonic_clock=clock.clock,
            pause_sleep=clock.sleep,
        )
        run_task = asyncio.create_task(
            scheduler.run(
                [
                    _FakeScenario("s1", "id-1", requires_tool_evidence=False),
                    _FakeScenario("s2", "id-2", requires_tool_evidence=False),
                    _FakeScenario("s3", "id-3", requires_tool_evidence=False),
                ]
            )
        )

        # s1 hits 429 and enters wrapper.aclose() (end-chat cleanup barrier).
        await asyncio.wait_for(s1_in_cleanup.wait(), timeout=5.0)
        await clock.wait_until_sleeping()

        # BEFORE cleanup unblocks: provider_paused is ALREADY emitted!
        paused_events = [p for kind, p in outbound.events if kind == "provider_paused"]
        assert paused_events == [
            {"provider": "retell", "status_code": 429, "retry_after_s": 30, "queued": 2}
        ]

        # s2 finishes and releases its world WHILE s1 is STILL blocked in end-chat cleanup.
        release_s2.set()
        await asyncio.wait_for(s2_finished.wait(), timeout=5.0)
        for _ in range(10):
            await asyncio.sleep(0)

        # Queued s3 MUST remain held while s1 is blocked in cleanup!
        assert "s3" not in dispatched

        # Unblock s1 cleanup; final outcome + CONNECTIVITY usage complete with no duplicate pause.
        release_s1_cleanup.set()
        for _ in range(10):
            await asyncio.sleep(0)
        assert len([p for kind, p in outbound.events if kind == "provider_paused"]) == 1
        assert "s3" not in dispatched

        # Resume after Retry-After=30 -> s1 attempt 2 and s3 both dispatch and pass.
        clock.release_next_sleep()
        result = await asyncio.wait_for(run_task, timeout=5.0)
        await pool.close()

        assert [r.status for r in result.receipts] == ["passed", "passed", "passed"]
        assert [p for kind, p in outbound.events if kind == "provider_resumed"] == [
            {"provider": "retell"}
        ]
        failed_usage = [
            record for record in usage_reporter.records if record["outcome"] == "failed"
        ]
        assert len(failed_usage) == 1
        assert failed_usage[0]["failure_domain"] is FailureDomain.CONNECTIVITY

    asyncio.run(run_scenario())


def test_isolated_chat_worker_signals_pause_before_cleanup_barrier(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os
    import socket as stdlib_socket

    from fi.alk.harness import chat_worker, isolated_process

    bundle_dir = tmp_path / "bundle"
    _write_retell_bundle(bundle_dir, ("s1", "s2", "s3"))

    s1_failed_marker = tmp_path / "s1_failed_once"
    s3_dispatched_marker = tmp_path / "s3_dispatched"

    # Parent-owned TCP barrier sockets for child synchronization (zero real sleeps).
    s1_start_srv = stdlib_socket.socket(stdlib_socket.AF_INET, stdlib_socket.SOCK_STREAM)
    s1_start_srv.settimeout(45.0)
    s1_start_srv.bind(("127.0.0.1", 0))
    s1_start_srv.listen(4)
    s1_start_port = s1_start_srv.getsockname()[1]

    s1_barrier_srv = stdlib_socket.socket(stdlib_socket.AF_INET, stdlib_socket.SOCK_STREAM)
    s1_barrier_srv.settimeout(45.0)
    s1_barrier_srv.bind(("127.0.0.1", 0))
    s1_barrier_srv.listen(4)
    s1_barrier_port = s1_barrier_srv.getsockname()[1]

    s2_barrier_srv = stdlib_socket.socket(stdlib_socket.AF_INET, stdlib_socket.SOCK_STREAM)
    s2_barrier_srv.settimeout(45.0)
    s2_barrier_srv.bind(("127.0.0.1", 0))
    s2_barrier_srv.listen(4)
    s2_barrier_port = s2_barrier_srv.getsockname()[1]

    worker_script = tmp_path / "throttled_chat_worker.py"
    worker_lines = [
        "import asyncio",
        "import socket",
        "from pathlib import Path",
        "from fi.alk.harness import chat_worker, isolated_process, retell_chat_call_runner",
        "from fi.alk.harness.retell_chat_call_runner import RetellChatError, RetellChatWrapper",
        "from fi.alk.harness.run.conversation import Exchange, Transcript",
        f"S1_FAILED = Path({str(s1_failed_marker)!r})",
        f"S3_DISPATCHED = Path({str(s3_dispatched_marker)!r})",
        f"S1_START_PORT = {s1_start_port}",
        f"S1_PORT = {s1_barrier_port}",
        f"S2_PORT = {s2_barrier_port}",
        "def _wait_barrier(port: int) -> None:",
        "    with socket.create_connection(('127.0.0.1', port), timeout=45) as sock:",
        "        sock.recv(1)",
        "async def fake_drive(target, *_args, **_kwargs):",
        "    key = target._scenario_key",
        "    if key == 's3':",
        "        S3_DISPATCHED.touch()",
        "        return Transcript(exchanges=[Exchange(speaker='caller', text='hi'), Exchange(speaker='agent', text='done')])",
        "    if key == 's2':",
        "        await asyncio.to_thread(_wait_barrier, S2_PORT)",
        "        return Transcript(exchanges=[Exchange(speaker='caller', text='hi'), Exchange(speaker='agent', text='done')])",
        "    if key == 's1' and not S1_FAILED.exists():",
        "        await asyncio.to_thread(_wait_barrier, S1_START_PORT)",
        "        S1_FAILED.touch()",
        "        target._wrapper._chat_id = 'chat-s1'",
        "        raise RetellChatError('retell 429', status=429, retry_after_s=25)",
        "    return Transcript(exchanges=[Exchange(speaker='caller', text='hi'), Exchange(speaker='agent', text='done')])",
        "async def fake_aclose(self):",
        "    if self._chat_id == 'chat-s1':",
        "        self._chat_id = None",
        "        await asyncio.to_thread(_wait_barrier, S1_PORT)",
        "retell_chat_call_runner._drive_conversation = fake_drive",
        "RetellChatWrapper.aclose = fake_aclose",
        "isolated_process.run_worker(chat_worker.main, cancel_on_stop=True)",
    ]
    worker_script.write_text("\n".join(worker_lines) + "\n", encoding="utf-8")

    src_dir = str(Path(isolated_process.__file__).resolve().parents[3])
    real_run_json_worker = isolated_process.run_json_worker

    async def patched_worker(_module: str, payload: Any, *, environ: Any, **kwargs: Any) -> Any:
        worker_env = {**environ, "PYTHONPATH": os.pathsep.join([str(tmp_path), src_dir])}
        return await real_run_json_worker(
            "throttled_chat_worker", payload, environ=worker_env, **kwargs
        )

    monkeypatch.setattr(chat_worker, "run_json_worker", patched_worker)

    usage_reporter = _RecordingUsageReporter()
    context = cr.CallRunnerContext(
        job=_retell_chat_job("job-isolated-barrier", 3),
        bundle_dir=bundle_dir,
        work_directory=tmp_path / "work",
        evidence_seam=None,
        target_provider_secret_values={"RETELL_API_KEY": "retell-secret"},
        attempt_number=1,
        usage_reporter=usage_reporter,  # type: ignore[arg-type]
    )

    async def run_scenario() -> None:
        clock = ManualPauseClock()
        outbound = _RecordingOutbound()
        pool = hs.WorldPool(
            _NativeRetellProvisioner(2),
            bundle=object(),
            source=tmp_path / "source",
            bundle_dir=bundle_dir,
            work_directory=tmp_path,
            instances=2,
            outbound=outbound,
        )
        await pool.start()

        s2_finished = asyncio.Event()
        orig_receipt = outbound.receipt

        async def track_receipt(receipt: hs.ResultReceipt) -> None:
            await orig_receipt(receipt)
            if receipt.scenario_key == "s2":
                s2_finished.set()

        outbound.receipt = track_receipt  # type: ignore[method-assign]

        runner = chat_worker.IsolatedChatCallRunner(_DummyUploader(), context)
        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=_FakeWorldFactory(),
            call_runner=runner,
            outbound=outbound,
            job_seed=1,
            monotonic_clock=clock.clock,
            pause_sleep=clock.sleep,
        )
        run_task = asyncio.create_task(
            scheduler.run(
                [
                    _FakeScenario("s1", "id-1", requires_tool_evidence=False),
                    _FakeScenario("s2", "id-2", requires_tool_evidence=False),
                    _FakeScenario("s3", "id-3", requires_tool_evidence=False),
                ]
            )
        )

        s1_start_conn = None
        s1_conn = None
        s2_conn = None
        try:
            # Wait for both s2 and s1 workers to be in flight via explicit socket barriers.
            s2_conn, _ = await asyncio.wait_for(
                asyncio.to_thread(s2_barrier_srv.accept), timeout=45.0
            )
            s1_start_conn, _ = await asyncio.wait_for(
                asyncio.to_thread(s1_start_srv.accept), timeout=45.0
            )
            # Release s1 to hit 429 and block inside end-chat cleanup.
            s1_start_conn.sendall(b"g")
            s1_start_conn.close()
            s1_start_conn = None
            s1_conn, _ = await asyncio.wait_for(
                asyncio.to_thread(s1_barrier_srv.accept), timeout=45.0
            )
            await asyncio.wait_for(clock.wait_until_sleeping(), timeout=5.0)

            # WHILE s1 subprocess is STILL blocked inside end-chat cleanup:
            # provider_paused already arrived across the worker channel socket!
            paused_events = [p for kind, p in outbound.events if kind == "provider_paused"]
            assert paused_events == [
                {"provider": "retell", "status_code": 429, "retry_after_s": 25, "queued": 2}
            ]

            # Let s2 finish and free its world while s1 is STILL blocked in end-chat cleanup.
            s2_conn.sendall(b"g")
            s2_conn.close()
            s2_conn = None
            await asyncio.wait_for(s2_finished.wait(), timeout=45.0)
            for _ in range(10):
                await asyncio.sleep(0)

            # Queued s3 MUST stay held while s1 subprocess is blocked in end-chat cleanup!
            assert not s3_dispatched_marker.exists()

            # Release s1's end-chat cleanup barrier; subprocess exits and delivers outcome cleanly.
            s1_conn.sendall(b"g")
            s1_conn.close()
            s1_conn = None
            for _ in range(10):
                await asyncio.sleep(0)
            assert len([p for kind, p in outbound.events if kind == "provider_paused"]) == 1
            assert not s3_dispatched_marker.exists()

            # Release the 25s pause -> s1 attempt 2 and s3 both dispatch and pass.
            clock.release_next_sleep()
            result = await asyncio.wait_for(run_task, timeout=45.0)
        finally:
            for conn in (s1_start_conn, s1_conn, s2_conn):
                if conn is not None:
                    conn.close()
            s1_start_srv.close()
            s1_barrier_srv.close()
            s2_barrier_srv.close()
            await pool.close()

        assert [r.status for r in result.receipts] == ["passed", "passed", "passed"]
        assert s3_dispatched_marker.exists()
        assert [p for kind, p in outbound.events if kind == "provider_resumed"] == [
            {"provider": "retell"}
        ]

    asyncio.run(run_scenario())


def test_voice_call_runner_signals_pause_before_artifact_upload_barrier(
    tmp_path: Path,
) -> None:
    bundle_dir = tmp_path / "bundle"
    for key in ("s1", "s2", "s3"):
        scenario_dir = bundle_dir / "scenarios" / key
        scenario_dir.mkdir(parents=True)
        (scenario_dir / "scenario.json").write_text(
            json.dumps(
                {
                    "scenario_key": key,
                    "instruction": "Book an appointment",
                    "persona": {"name": "Caller", "background": "Needs help"},
                }
            ),
            encoding="utf-8",
        )

    usage_reporter = _RecordingUsageReporter()
    secrets = {
        "LIVEKIT_API_KEY": "lk-key",
        "LIVEKIT_API_SECRET": "lk-secret",
        "DEEPGRAM_API_KEY": "dg-key",
        "GEMINI_API_KEY": "gm-key",
        "VAPI_API_KEY": "vapi-key",
    }
    context = cr.CallRunnerContext(
        job=_voice_job("vapi"),
        bundle_dir=bundle_dir,
        work_directory=tmp_path / "work",
        evidence_seam=None,
        target_provider_secret_values=secrets,
        simulator_provider_secret_values=secrets,
        attempt_number=1,
        usage_reporter=usage_reporter,  # type: ignore[arg-type]
    )

    async def run_scenario() -> None:
        clock = ManualPauseClock()
        outbound = _RecordingOutbound()
        pool = _make_pool(tmp_path, 2, outbound)
        await pool.start()

        s1_upload_started = asyncio.Event()
        release_s1_upload = asyncio.Event()
        s2_in_flight = asyncio.Event()
        release_s2 = asyncio.Event()
        s2_finished = asyncio.Event()
        dispatched: list[str] = []
        uploaded_for: list[str] = []
        s1_failed_once = False

        class _BarrierUploader:
            async def upload_artifact(
                self, data: bytes, *, kind: ob.ArtifactKind, scenario_key: str
            ) -> str:
                del data
                uploaded_for.append(f"{scenario_key}:{kind.value}")
                if scenario_key == "s1" and not release_s1_upload.is_set():
                    s1_upload_started.set()
                    await release_s1_upload.wait()
                return f"art-{len(uploaded_for)}"

        async def fake_place_call(spec: Any, **_kwargs: Any) -> SimulationReport:
            nonlocal s1_failed_once
            scenario_key = spec.scenario.name
            dispatched.append(scenario_key)
            now = datetime(2026, 12, 4, 12, 0, 0, tzinfo=timezone.utc)
            persona = SimPersona(
                persona={"name": "Caller"}, situation="Book", outcome="Booked"
            )
            if scenario_key == "s1" and not s1_failed_once:
                await s2_in_flight.wait()
                s1_failed_once = True
                failure = SimulationFailure(
                    stage=FailureStage.PREPARING,
                    code="web_bridge_start_failed",
                    message="Failed to start the provider web bridge",
                    provider="vapi",
                    retryable=True,
                    details={
                        "provider": "vapi",
                        "http_status": 429,
                        "retry_after_s": 18,
                    },
                )
                return SimulationReport(
                    run_id=spec.run_id,
                    plan_id="plan-1",
                    spec_hash="hash-1",
                    status=RunStatus.FAILED,
                    started_at=now,
                    ended_at=now,
                    artifacts=ArtifactManifest(run_id=spec.run_id),
                    failure=failure,
                    test_cases=[
                        SimulationTestCaseResult(
                            test_case_id="case-s1",
                            status=CaseStatus.FAILED,
                            persona=persona,
                            started_at=now,
                            ended_at=now,
                            result=SimTestCaseResult(
                                persona=persona,
                                transcript="caller: hello",
                                messages=[{"role": "user", "content": "hello"}],
                                metadata={},
                            ),
                            failure=failure,
                        )
                    ],
                )
            if scenario_key == "s2":
                s2_in_flight.set()
                await release_s2.wait()
            return SimulationReport(
                run_id=spec.run_id,
                plan_id="plan-1",
                spec_hash="hash-1",
                status=RunStatus.COMPLETED,
                started_at=now,
                ended_at=now,
                artifacts=ArtifactManifest(run_id=spec.run_id),
                test_cases=[
                    SimulationTestCaseResult(
                        test_case_id=f"case-{scenario_key}",
                        status=CaseStatus.COMPLETED,
                        persona=persona,
                        started_at=now,
                        ended_at=now,
                        result=SimTestCaseResult(
                            persona=persona,
                            transcript="caller: hi\nagent: done",
                            messages=[
                                {"role": "user", "content": "hi"},
                                {"role": "assistant", "content": "done"},
                            ],
                            metadata={},
                        ),
                    )
                ],
            )

        orig_receipt = outbound.receipt

        async def track_receipt(receipt: hs.ResultReceipt) -> None:
            await orig_receipt(receipt)
            if receipt.scenario_key == "s2":
                s2_finished.set()

        outbound.receipt = track_receipt  # type: ignore[method-assign]

        runner = cr.CallRunnerImpl(
            _BarrierUploader(),
            context,
            place_call=fake_place_call,
            environ={"LIVEKIT_URL": "wss://example.livekit.cloud"},
        )
        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=_FakeWorldFactory(),
            call_runner=runner,
            outbound=outbound,
            job_seed=1,
            monotonic_clock=clock.clock,
            pause_sleep=clock.sleep,
        )
        run_task = asyncio.create_task(
            scheduler.run(
                [
                    _FakeScenario("s1", "id-1", requires_tool_evidence=False),
                    _FakeScenario("s2", "id-2", requires_tool_evidence=False),
                    _FakeScenario("s3", "id-3", requires_tool_evidence=False),
                ]
            )
        )

        # s1 hits 429 and enters transcript artifact upload barrier.
        await asyncio.wait_for(s1_upload_started.wait(), timeout=5.0)
        await clock.wait_until_sleeping()

        # BEFORE artifact upload finishes: provider_paused is ALREADY emitted!
        assert [p for kind, p in outbound.events if kind == "provider_paused"] == [
            {"provider": "vapi", "status_code": 429, "retry_after_s": 18, "queued": 2}
        ]

        # s2 completes and releases its world while s1 is STILL blocked uploading its transcript.
        release_s2.set()
        await asyncio.wait_for(s2_finished.wait(), timeout=5.0)
        for _ in range(10):
            await asyncio.sleep(0)

        # Queued s3 MUST stay held while s1 is blocked uploading artifacts!
        assert "s3" not in dispatched

        # Unblock s1 upload -> no duplicate pause, partial artifact preserved, CONNECTIVITY usage recorded.
        release_s1_upload.set()
        for _ in range(10):
            await asyncio.sleep(0)
        assert len([p for kind, p in outbound.events if kind == "provider_paused"]) == 1
        assert "s1:transcript" in uploaded_for
        assert "s3" not in dispatched

        # Release the 18s pause -> s1 attempt 2 and s3 both run and pass.
        clock.release_next_sleep()
        result = await asyncio.wait_for(run_task, timeout=5.0)
        await pool.close()

        assert [r.status for r in result.receipts] == ["passed", "passed", "passed"]
        assert [p for kind, p in outbound.events if kind == "provider_resumed"] == [
            {"provider": "vapi"}
        ]
        failed_usage = [
            record for record in usage_reporter.records if record["outcome"] == "failed"
        ]
        assert len(failed_usage) == 1
        assert failed_usage[0]["failure_domain"] is FailureDomain.CONNECTIVITY

    asyncio.run(run_scenario())


def test_voice_worker_channel_delivers_provider_throttled_immediately() -> None:
    import socket as stdlib_socket

    from fi.alk.harness.isolated_process import WorkerChannelClient, _serve
    from fi.simulate.simulation.engines.livekit import (
        PROVIDER_THROTTLED,
        _announce_provider_throttled,
    )

    async def check_channel() -> None:
        received: list[tuple[str, int, int]] = []

        async def on_throttled(
            provider: str, status_code: int, retry_after_s: int
        ) -> None:
            received.append((provider, status_code, retry_after_s))

        serve = cr._call_connected_server(
            None,
            "s1",
            asyncio.get_running_loop(),
            on_provider_throttled=on_throttled,
        )
        assert serve is not None

        parent_sock, child_sock = stdlib_socket.socketpair()
        server_task = asyncio.create_task(_serve(parent_sock, serve))
        client = WorkerChannelClient(child_sock.detach())
        token = None
        try:
            async def send_throttle(
                provider: str, status_code: int, retry_after_s: int
            ) -> None:
                await client.send(
                    {
                        "op": "provider_throttled",
                        "provider": provider,
                        "status_code": status_code,
                        "retry_after_s": retry_after_s,
                    }
                )

            token = PROVIDER_THROTTLED.set(send_throttle)
            outcome = _web_bridge_start_failure(
                VapiWebSocketError(
                    "vapi_create_failed",
                    429,
                    retry_after_s=22,
                ),
                provider="vapi",
            )
            await _announce_provider_throttled(outcome)
            assert received == [("vapi", 429, 22)]
        finally:
            if token is not None:
                token.var.reset(token)
            client.close()
            await asyncio.wait_for(server_task, timeout=5.0)
            parent_sock.close()

    asyncio.run(check_channel())


def test_livekit_audio_bridge_signals_pause_before_bridge_and_connector_cleanup_barrier(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Real LiveKitAudioBridge + VapiWebSocketConnector notify the scheduler BEFORE
    connector.disconnect() and bridge.aclose() cleanup run."""
    from fi.simulate.simulation.bridge import livekit as bridge_livekit

    bundle_dir = tmp_path / "bundle"
    for key in ("s1", "s2", "s3"):
        scenario_dir = bundle_dir / "scenarios" / key
        scenario_dir.mkdir(parents=True)
        (scenario_dir / "scenario.json").write_text(
            json.dumps(
                {
                    "scenario_key": key,
                    "instruction": "Book an appointment",
                    "persona": {"name": "Caller", "background": "Needs help"},
                }
            ),
            encoding="utf-8",
        )

    usage_reporter = _RecordingUsageReporter()
    secrets = {
        "LIVEKIT_API_KEY": "lk-key",
        "LIVEKIT_API_SECRET": "lk-secret",
        "DEEPGRAM_API_KEY": "dg-key",
        "GEMINI_API_KEY": "gm-key",
        "VAPI_API_KEY": "vapi-key",
    }
    context = cr.CallRunnerContext(
        job=_voice_job("vapi"),
        bundle_dir=bundle_dir,
        work_directory=tmp_path / "work",
        evidence_seam=None,
        target_provider_secret_values=secrets,
        simulator_provider_secret_values=secrets,
        attempt_number=1,
        usage_reporter=usage_reporter,  # type: ignore[arg-type]
    )

    async def run_scenario() -> None:
        clock = ManualPauseClock()
        outbound = _RecordingOutbound()
        pool = _make_pool(tmp_path, 2, outbound)
        await pool.start()

        connector_disconnect_entered = asyncio.Event()
        release_connector_disconnect = asyncio.Event()
        bridge_aclose_entered = asyncio.Event()
        release_bridge_aclose = asyncio.Event()
        s2_in_flight = asyncio.Event()
        release_s2 = asyncio.Event()
        s2_finished = asyncio.Event()
        dispatched: list[str] = []
        s1_failed_once = False

        class _FakeParticipant:
            async def publish_track(self, *_args: Any, **_kwargs: Any) -> None:
                return None

        class _FakeRoom:
            def __init__(self) -> None:
                self.local_participant = _FakeParticipant()
                self.remote_participants: dict[str, Any] = {}

            def on(self, _event: str) -> Any:
                def decorator(fn: Any) -> Any:
                    return fn

                return decorator

            async def connect(self, *_args: Any, **_kwargs: Any) -> None:
                return None

            async def disconnect(self) -> None:
                bridge_aclose_entered.set()
                await release_bridge_aclose.wait()

        class _FakeResponse:
            status = 429
            headers = {"Retry-After": "24"}

            async def __aenter__(self) -> "_FakeResponse":
                return self

            async def __aexit__(self, *_args: Any) -> None:
                return None

        class _FakeSession:
            closed = False

            def post(self, *_args: Any, **_kwargs: Any) -> _FakeResponse:
                return _FakeResponse()

            async def close(self) -> None:
                connector_disconnect_entered.set()
                await release_connector_disconnect.wait()
                self.closed = True

        monkeypatch.setattr(bridge_livekit.rtc, "Room", _FakeRoom)
        class _FakeAudioSource:
            async def aclose(self) -> None:
                return None

        monkeypatch.setattr(
            bridge_livekit.rtc, "AudioSource", lambda *_a, **_kw: _FakeAudioSource()
        )
        monkeypatch.setattr(
            bridge_livekit.rtc.LocalAudioTrack,
            "create_audio_track",
            staticmethod(lambda *_a, **_kw: object()),
        )
        monkeypatch.setattr(vapi_bridge.aiohttp, "ClientSession", _FakeSession)

        async def fake_place_call(spec: Any, **_kwargs: Any) -> SimulationReport:
            nonlocal s1_failed_once
            scenario_key = spec.scenario.name
            dispatched.append(scenario_key)
            now = datetime(2026, 12, 4, 12, 0, 0, tzinfo=timezone.utc)
            persona = SimPersona(
                persona={"name": "Caller"}, situation="Book", outcome="Booked"
            )
            if scenario_key == "s1" and not s1_failed_once:
                await s2_in_flight.wait()
                s1_failed_once = True
                connector = VapiWebSocketConnector(
                    ConnectorConfig(
                        api_key="vapi-key",
                        assistant_id="asst_123",
                        api_url="https://api.vapi.ai/call",
                    )
                )
                bridge = bridge_livekit.LiveKitAudioBridge(
                    url="wss://example.livekit.cloud",
                    api_key="lk-key",
                    api_secret="lk-secret-012345678901234567890123",
                    room_name="room-s1",
                    identity="bridge-s1",
                    connector=connector,
                )
                try:
                    await bridge.connect()
                except Exception as exc:
                    case_outcome = _web_bridge_start_failure(exc, provider="vapi")
                    assert case_outcome.failure is not None
                    return SimulationReport(
                        run_id=spec.run_id,
                        plan_id="plan-1",
                        spec_hash="hash-1",
                        status=RunStatus.FAILED,
                        started_at=now,
                        ended_at=now,
                        artifacts=ArtifactManifest(run_id=spec.run_id),
                        failure=case_outcome.failure,
                        test_cases=[
                            SimulationTestCaseResult(
                                test_case_id="case-s1",
                                status=CaseStatus.FAILED,
                                persona=persona,
                                started_at=now,
                                ended_at=now,
                                failure=case_outcome.failure,
                            )
                        ],
                    )
                raise AssertionError("bridge.connect() should have raised VapiWebSocketError")
            if scenario_key == "s2":
                s2_in_flight.set()
                await release_s2.wait()
            return SimulationReport(
                run_id=spec.run_id,
                plan_id="plan-1",
                spec_hash="hash-1",
                status=RunStatus.COMPLETED,
                started_at=now,
                ended_at=now,
                artifacts=ArtifactManifest(run_id=spec.run_id),
                test_cases=[
                    SimulationTestCaseResult(
                        test_case_id=f"case-{scenario_key}",
                        status=CaseStatus.COMPLETED,
                        persona=persona,
                        started_at=now,
                        ended_at=now,
                        result=SimTestCaseResult(
                            persona=persona,
                            transcript="caller: hi\nagent: done",
                            messages=[
                                {"role": "user", "content": "hi"},
                                {"role": "assistant", "content": "done"},
                            ],
                            metadata={},
                        ),
                    )
                ],
            )

        orig_receipt = outbound.receipt

        async def track_receipt(receipt: hs.ResultReceipt) -> None:
            await orig_receipt(receipt)
            if receipt.scenario_key == "s2":
                s2_finished.set()

        outbound.receipt = track_receipt  # type: ignore[method-assign]

        runner = cr.CallRunnerImpl(
            _DummyUploader(),
            context,
            place_call=fake_place_call,
            environ={"LIVEKIT_URL": "wss://example.livekit.cloud"},
        )
        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=_FakeWorldFactory(),
            call_runner=runner,
            outbound=outbound,
            job_seed=1,
            monotonic_clock=clock.clock,
            pause_sleep=clock.sleep,
        )
        run_task = asyncio.create_task(
            scheduler.run(
                [
                    _FakeScenario("s1", "id-1", requires_tool_evidence=False),
                    _FakeScenario("s2", "id-2", requires_tool_evidence=False),
                    _FakeScenario("s3", "id-3", requires_tool_evidence=False),
                ]
            )
        )

        # s1 hits 429 and enters VapiWebSocketConnector.disconnect() cleanup barrier.
        await asyncio.wait_for(connector_disconnect_entered.wait(), timeout=5.0)
        await clock.wait_until_sleeping()

        # BEFORE connector.disconnect() OR bridge.aclose() completes:
        # provider_paused is ALREADY emitted!
        assert [p for kind, p in outbound.events if kind == "provider_paused"] == [
            {"provider": "vapi", "status_code": 429, "retry_after_s": 24, "queued": 2}
        ]

        # s2 finishes and releases its world while connector.disconnect() is STILL blocked!
        release_s2.set()
        await asyncio.wait_for(s2_finished.wait(), timeout=5.0)
        for _ in range(10):
            await asyncio.sleep(0)
        assert "s3" not in dispatched

        # Release connector.disconnect() -> enters LiveKitAudioBridge.aclose() room disconnect barrier!
        release_connector_disconnect.set()
        await asyncio.wait_for(bridge_aclose_entered.wait(), timeout=5.0)
        for _ in range(10):
            await asyncio.sleep(0)
        assert "s3" not in dispatched
        assert len([p for kind, p in outbound.events if kind == "provider_paused"]) == 1

        # Release bridge.aclose() -> no duplicate pause; s3 still held until Retry-After expires.
        release_bridge_aclose.set()
        for _ in range(10):
            await asyncio.sleep(0)
        assert len([p for kind, p in outbound.events if kind == "provider_paused"]) == 1
        assert "s3" not in dispatched

        # Release Retry-After=24 -> provider_resumed emits ONCE, s1 attempt 2 and s3 pass.
        clock.release_next_sleep()
        result = await asyncio.wait_for(run_task, timeout=5.0)
        await pool.close()

        assert [r.status for r in result.receipts] == ["passed", "passed", "passed"]
        assert [p for kind, p in outbound.events if kind == "provider_resumed"] == [
            {"provider": "vapi"}
        ]
        failed_usage = [
            record for record in usage_reporter.records if record["outcome"] == "failed"
        ]
        assert len(failed_usage) == 1
        assert failed_usage[0]["failure_domain"] is FailureDomain.CONNECTIVITY

    asyncio.run(run_scenario())


def test_retell_connector_notifies_throttle_before_disconnect_and_deduplicates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """RetellWebCallConnector notifies PROVIDER_THROTTLED before self.disconnect(),
    and _announce_provider_throttled deduplicates the already-notified exception."""
    from fi.simulate.simulation.engines.livekit import (
        PROVIDER_THROTTLED,
        _announce_provider_throttled,
    )

    async def check_retell_early_notify() -> None:
        order: list[str] = []
        notified: list[tuple[str, int, int]] = []

        async def on_throttled(
            provider: str, status_code: int, retry_after_s: int
        ) -> None:
            order.append("notified")
            notified.append((provider, status_code, retry_after_s))

        class _FakeResponse:
            status = 503
            headers = {"Retry-After": "40"}

            async def __aenter__(self) -> "_FakeResponse":
                return self

            async def __aexit__(self, *_args: Any) -> None:
                return None

        class _FakeSession:
            closed = False

            def post(self, *_args: Any, **_kwargs: Any) -> _FakeResponse:
                return _FakeResponse()

            async def close(self) -> None:
                order.append("disconnected")
                self.closed = True

        monkeypatch.setattr(retell_bridge.aiohttp, "ClientSession", lambda **_kw: _FakeSession())
        connector = RetellWebCallConnector(
            ConnectorConfig(
                api_key="retell-key",
                assistant_id="agent_123",
                api_url="https://api.retellai.com/v2/create-web-call",
            )
        )
        token = PROVIDER_THROTTLED.set(on_throttled)
        try:
            with pytest.raises(RetellWebCallError) as exc_info:
                await connector.connect()
            # Notification fired BEFORE connector.disconnect()!
            assert order == ["notified", "disconnected"]
            assert notified == [("retell", 503, 40)]

            # Later boundary (_announce_provider_throttled) deduplicates and does not notify twice.
            outcome = _web_bridge_start_failure(exc_info.value, provider="retell")
            await _announce_provider_throttled(outcome, exc=exc_info.value)
            assert notified == [("retell", 503, 40)]
        finally:
            PROVIDER_THROTTLED.reset(token)

    asyncio.run(check_retell_early_notify())


def test_chat_worker_provider_throttle_server_hands_off_non_blocking() -> None:
    """Minor 4 regression: _provider_throttle_server returns immediately without blocking an
    executor thread while awaiting on_throttled."""
    import time

    from fi.alk.harness.chat_worker import _provider_throttle_server

    async def exercise() -> tuple[float, list[tuple[str, int, int]]]:
        loop = asyncio.get_running_loop()
        gate = asyncio.Event()
        delivered = asyncio.Event()
        seen: list[tuple[str, int, int]] = []

        async def slow_on_throttled(provider: str, status_code: int, retry_after_s: int) -> None:
            await gate.wait()
            seen.append((provider, status_code, retry_after_s))
            delivered.set()

        serve = _provider_throttle_server(slow_on_throttled, loop)
        assert serve is not None

        t0 = time.monotonic()
        reply = await asyncio.to_thread(
            serve,
            {
                "op": "provider_throttled",
                "provider": "Retell",
                "status_code": 429,
                "retry_after_s": 12,
            },
        )
        elapsed = time.monotonic() - t0
        assert reply == {}
        assert seen == []

        gate.set()
        await asyncio.wait_for(delivered.wait(), timeout=2.0)
        return elapsed, seen

    elapsed, seen = asyncio.run(exercise())
    assert elapsed < 0.25
    assert seen == [("retell", 429, 12)]
