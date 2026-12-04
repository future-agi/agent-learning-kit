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
    ) -> None:
        self.scenario_key = scenario_key
        self.scenario_id = scenario_id
        self.sub_goals = tuple(sub_goals or [_FakeSubGoal("goal", lambda _w, _c: None)])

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


def test_last_scenario_exhausted_does_not_sleep_when_zero_queued(tmp_path: Path) -> None:
    async def run_scenario() -> None:
        clock = ManualPauseClock()
        clock.enable_auto_advance()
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
        result = await asyncio.wait_for(
            scheduler.run([_FakeScenario("s1", "id-1")]), timeout=5.0
        )
        await pool.close()

        assert result.receipts[0].status == "errored"
        assert result.receipts[0].scenario_attempt == 2
        assert result.receipts[0].failure is not None
        assert result.receipts[0].failure.code == "provider_rate_limited"
        assert result.receipts[0].failure.domain == FailureDomain.CONNECTIVITY.value
        # Only attempt 1 paused (queued=1 for attempt 2); attempt 2 had 0 remaining calls.
        assert clock.recorded_sleeps == [15.0]
        assert len([e for e in outbound.events if e[0] == "provider_paused"]) == 1
        assert len([e for e in outbound.events if e[0] == "provider_resumed"]) == 1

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
