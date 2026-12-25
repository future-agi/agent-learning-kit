"""The async trainer SDK and the SDK changes it brought: parity with the sync client, closing under cancellation,
many sessions on one loop, the keepalive, and which failures drop a sample rather than stop a run."""

from __future__ import annotations

import asyncio
import time
import warnings
from collections.abc import Mapping
from typing import Any

import httpx
import pytest
import requests
from trainer_fakes import KEYS, TERMINAL, AsyncService, Service

from fi.alk import trainer as sync_sdk
from fi.alk import trainer_async
from fi.alk.trainer import (
    ActionAmbiguous,
    CapacityFull,
    TrainerError,
    drop_reason,
    episode,
)
from fi.alk.trainer_async import async_episode, async_tasks

ENV = "retail@retail_base"


def _run(coro):
    return asyncio.run(coro)


# --- parity --------------------------------------------------------------------------------------------------------


def test_async_and_sync_send_the_same_calls_and_read_the_same_result() -> None:
    sync_service = Service(reward=1.0)
    with episode(
        ENV, index=0, transport=sync_service, keepalive_seconds=None, **KEYS
    ) as ep:
        ep.call("refund", order_id="ORD-1")
        sync_result = ep.finish()

    async def go():
        async with async_episode(
            ENV,
            index=0,
            transport=AsyncService(service),
            keepalive_seconds=None,
            **KEYS,
        ) as ep:
            await ep.call("refund", order_id="ORD-1")
            return await ep.finish()

    service = Service(reward=1.0)
    async_result = _run(go())
    assert async_result == sync_result
    assert service.paths() == sync_service.paths()
    assert service.paths()[-2:] == ["delete", "delete_session"]


def test_an_ungraded_async_trial_has_no_reward_not_a_zero() -> None:
    async def go():
        async with async_episode(
            ENV,
            index=0,
            transport=AsyncService(Service(reward=None, graded=False)),
            keepalive_seconds=None,
            **KEYS,
        ) as ep:
            return await ep.finish()

    result = _run(go())
    assert result.reward is None and result.usable is False


def test_terminal_tool_is_public_and_read_from_the_listing() -> None:
    with episode(
        ENV, index=0, transport=Service(), keepalive_seconds=None, **KEYS
    ) as ep:
        assert ep.terminal_tool == TERMINAL


def test_async_tasks_lists_handles() -> None:
    assert _run(async_tasks(ENV, transport=AsyncService(), **KEYS)) == ["h1", "h2"]


# --- closing survives cancellation ---------------------------------------------------------------------------------


def test_a_rollout_cancelled_mid_call_still_releases_episode_and_session() -> None:
    fake = AsyncService()

    async def go():
        fake.hold["/call"] = asyncio.Event()  # the call never answers

        async def rollout():
            async with async_episode(
                ENV, index=0, transport=fake, keepalive_seconds=None, **KEYS
            ) as ep:
                await ep.call("refund", order_id="ORD-1")

        task = asyncio.ensure_future(rollout())
        while "/call" not in fake.entered:
            await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    _run(go())
    assert fake.inner.paths()[-2:] == ["delete", "delete_session"]


def test_a_second_cancel_during_the_close_does_not_stop_the_release() -> None:
    fake = AsyncService()

    async def go():
        fake.hold["/call"] = asyncio.Event()
        fake.hold["/delete"] = asyncio.Event()  # the close itself is slow

        async def rollout():
            async with async_episode(
                ENV, index=0, transport=fake, keepalive_seconds=None, **KEYS
            ) as ep:
                await ep.call("refund", order_id="ORD-1")

        task = asyncio.ensure_future(rollout())
        while "/call" not in fake.entered:
            await asyncio.sleep(0)
        task.cancel()
        while "/delete" not in fake.entered:
            await asyncio.sleep(0)
        task.cancel()  # cancelled again, while closing
        with pytest.raises(asyncio.CancelledError):
            await task
        fake.hold["/delete"].set()
        for _ in range(50):
            await asyncio.sleep(0)

    _run(go())
    assert fake.inner.paths()[-2:] == ["delete", "delete_session"], (
        "the shielded close must finish both calls"
    )


# --- many sessions on one loop -------------------------------------------------------------------------------------


def test_twenty_concurrent_episodes_on_one_loop_each_open_and_close_once() -> None:
    service = Service()

    async def one(i: int):
        async with async_episode(
            ENV,
            index=i,
            transport=AsyncService(service),
            keepalive_seconds=None,
            **KEYS,
        ) as ep:
            await ep.call("refund", order_id=f"ORD-{i}")
            return await ep.finish()

    async def go():
        return await asyncio.gather(*(one(i) for i in range(20)))

    results = _run(go())
    assert all(r.usable for r in results)
    paths = service.paths()
    assert paths.count("create_session") == 20 and paths.count("delete_session") == 20


# --- keepalive -----------------------------------------------------------------------------------------------------


def test_async_keepalive_pings_an_idle_session_and_not_a_busy_one() -> None:
    service = Service()

    async def go():
        async with async_episode(
            ENV,
            index=0,
            transport=AsyncService(service),
            keepalive_seconds=0.05,
            **KEYS,
        ):
            await asyncio.sleep(0.3)

    _run(go())
    assert service.paths().count("ping") >= 2

    busy = AsyncService()

    async def busy_go():
        busy.hold["/call"] = asyncio.Event()
        async with async_episode(
            ENV, index=0, transport=busy, keepalive_seconds=0.05, **KEYS
        ) as ep:
            call = asyncio.ensure_future(ep.call("refund", order_id="ORD-1"))
            await asyncio.sleep(0.3)
            busy.hold["/call"].set()
            await call

    _run(busy_go())
    assert busy.inner.paths().count("ping") == 0, (
        "a call in flight already keeps the session alive"
    )


def test_sync_keepalive_pings_from_its_own_thread_after_silence() -> None:
    service = Service()
    with episode(ENV, index=0, transport=service, keepalive_seconds=0.05, **KEYS):
        time.sleep(0.4)
    assert service.paths().count("ping") >= 2
    quiet = Service()
    with episode(ENV, index=0, transport=quiet, keepalive_seconds=None, **KEYS):
        time.sleep(0.15)
    assert quiet.paths().count("ping") == 0


# --- waiting for capacity, and what a failure means ------------------------------------------------------------------


def _clock(monkeypatch, module) -> None:
    now = [0.0]

    async def fake_async_sleep(seconds):
        now[0] += seconds

    monkeypatch.setattr(module, "_now", lambda: now[0])
    if module is trainer_async:
        monkeypatch.setattr(module, "_sleep", fake_async_sleep)
    else:
        monkeypatch.setattr(module, "_sleep", lambda s: now.__setitem__(0, now[0] + s))


def test_giving_up_on_the_org_session_cap_raises_rl_session_limit_sync_and_async(
    monkeypatch,
) -> None:
    for module in (sync_sdk, trainer_async):
        _clock(monkeypatch, module)
    service = Service()
    service.starting["/create"] = CapacityFull(30)
    with pytest.raises(TrainerError) as sync_error:
        with episode(ENV, index=0, transport=service, keepalive_seconds=None, **KEYS):
            pass
    assert sync_error.value.code == "rl_session_limit"
    assert service.paths()[-1] == "delete_session", "the session must still be closed"

    async def go():
        async with async_episode(
            ENV,
            index=0,
            transport=AsyncService(service),
            keepalive_seconds=None,
            **KEYS,
        ):
            pass

    with pytest.raises(TrainerError) as async_error:
        _run(go())
    assert async_error.value.code == "rl_session_limit"
    assert drop_reason(async_error.value) == "rl_session_limit"


def test_a_boot_that_never_finishes_is_not_reported_as_the_session_cap(
    monkeypatch,
) -> None:
    _clock(monkeypatch, sync_sdk)
    service = Service()
    service.starting["/create"] = sync_sdk.BackendStarting(30)
    with pytest.raises(TrainerError) as error:
        with episode(ENV, index=0, transport=service, keepalive_seconds=None, **KEYS):
            pass
    assert error.value.code is None and "still starting" in str(error.value)


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (TrainerError("closed", code="session_expired", status=410), "session_expired"),
        (TrainerError("closed", code=None, status=410), "session_closed"),
        (TrainerError("lost", code="sandbox_lost", status=502), "sandbox_lost"),
        (TrainerError("cap", code="rl_session_limit"), "rl_session_limit"),
        (ActionAmbiguous("dropped"), "action_ambiguous"),
        (TrainerError("key", status=401), None),
        (TrainerError("route", status=403), None),
        (TrainerError("test", code="test_split_refused", status=403), None),
        (TrainerError("cancelled", code="session_cancelled", status=410), None),
        (TrainerError("outage", code="sandbox_isolation_unavailable", status=410), None),
        (TrainerError("other", status=400), None),
        (TrainerError("refused", code="terminal_refused"), "terminal_refused"),
        (TrainerError("unreadable", code="result_unreadable"), "result_unreadable"),
        (httpx.ReadTimeout("timed out"), "transport_error"),
        (requests.ReadTimeout("timed out"), "transport_error"),
        (TrainerError("bad gateway", status=502), "transport_error"),
        (TrainerError("unavailable", status=503), "transport_error"),
        (TrainerError("gateway timeout", status=504), "transport_error"),
        (ValueError("bug"), None),
    ],
)
def test_which_failures_drop_a_sample(error, reason) -> None:
    assert drop_reason(error) == reason


def test_a_410_on_a_call_stream_keeps_its_code_and_status() -> None:
    with pytest.raises(TrainerError) as error:
        sync_sdk._refuse_stream(410, '{"error": "session_expired", "message": "idle"}')
    assert (error.value.code, error.value.status) == ("session_expired", 410)
    with pytest.raises(TrainerError) as bad_gw:
        sync_sdk._refuse_stream(502, "bad gateway")
    assert bad_gw.value.status == 502
    assert drop_reason(bad_gw.value) == "transport_error"


def test_the_connection_pool_an_episode_opens_is_closed_however_it_ends(
    monkeypatch,
) -> None:
    """Thousands of rollouts must not leak a connection pool each."""
    made: list = []

    class Pool(AsyncService):
        def __init__(self, **_):
            super().__init__()
            self.closed = 0
            made.append(self)

        async def aclose(self):
            self.closed += 1

    monkeypatch.setattr(trainer_async, "HttpxAsyncTransport", Pool)

    async def finished():
        async with async_episode(ENV, index=0, keepalive_seconds=None, **KEYS) as ep:
            await ep.finish()

    async def failing():
        async with async_episode(ENV, index=0, keepalive_seconds=None, **KEYS):
            raise RuntimeError("the trainer step failed")

    _run(finished())
    with pytest.raises(RuntimeError):
        _run(failing())
    _run(async_tasks(ENV, **KEYS))
    assert [p.closed for p in made] == [1, 1, 1]


def test_no_unreleased_warning_on_a_clean_async_finish() -> None:
    async def go():
        async with async_episode(
            ENV, index=0, transport=AsyncService(), keepalive_seconds=None, **KEYS
        ) as ep:
            return await ep.finish()

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        assert _run(go()).usable


# --- review round 1 ----------------------------------------------------------------------------------------------


def test_a_cancel_after_the_session_id_but_before_create_still_closes_the_session() -> (
    None
):
    class SlowCreateSession(AsyncService):
        """Sends the session id, then keeps the stream open: the window before ``/create``."""

        async def stream(self, method, url, *, headers, json_body=None):
            if url.endswith("/create_session"):
                self.inner.calls.append((url, json_body))
                yield "task_id", "sid-1"
                self.entered["sid"] = asyncio.Event()
                await asyncio.Event().wait()
            else:
                async for event in super().stream(
                    method, url, headers=headers, json_body=json_body
                ):
                    yield event

    fake = SlowCreateSession()

    async def go():
        async def rollout():
            async with async_episode(
                ENV, index=0, transport=fake, keepalive_seconds=None, **KEYS
            ):
                pass

        task = asyncio.ensure_future(rollout())
        while "sid" not in fake.entered:
            await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    _run(go())
    assert fake.inner.paths() == ["create_session", "delete_session"], (
        "the session id exists, so it must be closed"
    )


def test_the_keepalive_task_has_finished_before_the_session_is_closed(
    monkeypatch,
) -> None:
    service = Service()
    order: list[str] = []

    async def slow_to_stop(*_):
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await asyncio.sleep(0.05)
            order.append("keepalive stopped")
            raise

    original = service.request

    def recording(method, url, **kwargs):
        if url.endswith("/delete_session"):
            order.append("delete_session")
        return original(method, url, **kwargs)

    service.request = recording
    monkeypatch.setattr(trainer_async, "_keepalive", slow_to_stop)

    async def go():
        async with async_episode(
            ENV,
            index=0,
            transport=AsyncService(service),
            keepalive_seconds=60.0,
            **KEYS,
        ):
            await asyncio.sleep(0)

    _run(go())
    assert order == ["keepalive stopped", "delete_session"], (
        "a cancelled pinger left pending outlives the release"
    )


def test_a_refused_terminal_tool_is_a_dropped_sample_not_a_stopped_run() -> None:
    service = Service()
    service.terminal = lambda: {"ok": False, "error": "episode_finished"}

    async def go():
        async with async_episode(
            ENV,
            index=0,
            transport=AsyncService(service),
            keepalive_seconds=None,
            **KEYS,
        ) as ep:
            await ep.finish()

    with pytest.raises(TrainerError) as error:
        _run(go())
    assert drop_reason(error.value) == "terminal_refused"
    with pytest.raises(TrainerError) as sync_error:
        with episode(
            ENV, index=0, transport=service, keepalive_seconds=None, **KEYS
        ) as ep:
            ep.finish()
    assert drop_reason(sync_error.value) == "terminal_refused"


def test_failed_pings_are_logged_sync_and_async(caplog) -> None:
    service = Service()
    service.starting["/ping"] = RuntimeError("ping refused")

    async def go():
        async with async_episode(
            ENV,
            index=0,
            transport=AsyncService(service),
            keepalive_seconds=0.05,
            **KEYS,
        ):
            await asyncio.sleep(0.2)

    with caplog.at_level("WARNING"):
        _run(go())
        with episode(ENV, index=0, transport=service, keepalive_seconds=0.05, **KEYS):
            time.sleep(0.3)
    failed = [r for r in caplog.records if "keepalive ping failed" in r.getMessage()]
    assert {r.name for r in failed} == {"fi.alk.trainer", "fi.alk.trainer_async"}


def test_the_sync_keepalive_closes_the_connection_pool_it_opened(monkeypatch) -> None:
    made: list = []

    class Pool(Service):
        def __init__(self, timeout=None, create_timeout=None):
            super().__init__()
            self.timeout, self.closed = timeout, 0
            made.append(self)

        def close(self):
            self.closed += 1

    monkeypatch.setattr(sync_sdk, "RequestsTransport", Pool)
    for _ in range(3):
        with episode(ENV, index=0, keepalive_seconds=60.0, **KEYS):
            pass
    pings = [p for p in made if p.timeout == 30.0]
    assert len(pings) == 3 and [p.closed for p in pings] == [1, 1, 1]


def test_the_sync_episode_closes_its_own_connection_pool_however_it_ends(
    monkeypatch,
) -> None:
    """TRL opens thousands of sync episodes per run; none may leak a requests.Session."""
    made: list = []

    class Pool(Service):
        def __init__(self, timeout=None, create_timeout=None):
            super().__init__()
            self.closed = 0
            made.append(self)

        def close(self):
            self.closed += 1

    monkeypatch.setattr(sync_sdk, "RequestsTransport", Pool)
    with episode(ENV, index=0, keepalive_seconds=None, **KEYS) as ep:
        ep.finish()
    assert made[0].paths()[-1] == "delete_session"

    original = Pool.request

    def refuse_create(self, method, url, **kwargs):
        if url.endswith("/create"):
            return 401, {"error": "unauthorized"}
        return original(self, method, url, **kwargs)

    monkeypatch.setattr(Pool, "request", refuse_create)
    with pytest.raises(TrainerError):
        with episode(ENV, index=0, keepalive_seconds=None, **KEYS):
            pass

    def no_session(self, method, url, **kwargs):
        raise RuntimeError("connection refused")
        yield  # pragma: no cover

    monkeypatch.setattr(Pool, "stream", no_session)
    with pytest.raises(RuntimeError):
        with episode(ENV, index=0, keepalive_seconds=None, **KEYS):
            pass
    assert [p.closed for p in made] == [1, 1, 1]


def test_call_allows_tool_kwarg_and_ignores_spoofed_action_id() -> None:
    """P1.1: ``tool`` is positional-only and ``_action_id`` in model args is forwarded as input, not task_id."""
    sync_service = Service()
    with episode(
        ENV, index=0, transport=sync_service, keepalive_seconds=None, **KEYS
    ) as ep:
        res = ep.call("my_tool", tool="nested_tool", _action_id="spoofed")
        assert res.ok is True
    call_body = next(body for url, body in sync_service.calls if url.endswith("/call"))
    assert call_body["name"] == "my_tool"
    assert call_body["input"] == {"tool": "nested_tool", "_action_id": "spoofed"}
    assert call_body["task_id"] != "spoofed"

    async def run_async() -> None:
        async_service = AsyncService()
        async with async_episode(
            ENV, index=0, transport=async_service, keepalive_seconds=None, **KEYS
        ) as ep:
            res = await ep.call("my_tool", tool="nested_tool", _action_id="spoofed")
            assert res.ok is True
        body = next(b for url, b in async_service.inner.calls if url.endswith("/call"))
        assert body["name"] == "my_tool"
        assert body["input"] == {"tool": "nested_tool", "_action_id": "spoofed"}
        assert body["task_id"] != "spoofed"

    asyncio.run(run_async())


def test_idempotent_gets_retry_once_and_url_encode_format() -> None:
    """P1.2 & P2.2: /prompt and /task_tools retry once on transient errors/502-504, and format is quoted."""
    service = Service()
    prompt_attempts = 0
    original = service.request

    def flaky_prompt(method, url, **kwargs):
        nonlocal prompt_attempts
        if url.endswith("/prompt"):
            prompt_attempts += 1
            if prompt_attempts == 1:
                raise requests.ReadTimeout("transient read timeout")
        return original(method, url, **kwargs)

    service.request = flaky_prompt  # type: ignore[method-assign]
    with episode(ENV, index=0, transport=service, keepalive_seconds=None, **KEYS) as ep:
        assert "Refund order ORD-1" in ep.prompt()
    assert prompt_attempts == 2

    async def run_async() -> None:
        async_service = AsyncService()
        tools_attempts = 0
        orig = async_service.request

        async def flaky_tools(method, url, **kwargs):
            nonlocal tools_attempts
            if "/task_tools" in url:
                tools_attempts += 1
                if tools_attempts == 1:
                    return 502, {"detail": "bad gateway"}
            return await orig(method, url, **kwargs)

        async_service.request = flaky_tools  # type: ignore[method-assign]
        async with async_episode(
            ENV, index=0, transport=async_service, keepalive_seconds=None, **KEYS
        ) as ep:
            tools = await ep.tools("openai&extra=1")
            assert tools
        assert tools_attempts == 2
        assert any(
            "?format=openai%26extra%3D1" in url for url, _ in async_service.inner.calls
        )

    asyncio.run(run_async())


def test_keepalive_uses_dedicated_transport_for_requests_and_validates_interval(
    monkeypatch,
) -> None:
    """P2.4 & P3: injected RequestsTransport gets its own ping transport; non-positive keepalive fails."""
    with pytest.raises(ValueError, match="keepalive_seconds"):
        with episode(ENV, index=0, transport=Service(), keepalive_seconds=0, **KEYS):
            pass

    async def bad_async() -> None:
        async with async_episode(
            ENV, index=0, transport=AsyncService(), keepalive_seconds=-1, **KEYS
        ):
            pass

    with pytest.raises(ValueError, match="keepalive_seconds"):
        asyncio.run(bad_async())

    # HttpxAsyncTransport.aclose() does not close a caller-injected client.
    class FakeClient:
        closed = False

        async def aclose(self) -> None:
            self.closed = True

    from fi.alk import trainer_async as async_sdk

    external = FakeClient()
    transport = async_sdk.HttpxAsyncTransport(client=external)  # type: ignore[arg-type]
    asyncio.run(transport.aclose())
    assert external.closed is False

    # Sync _Keepalive touches tracked on failed ping to back off.
    class FailingTransport:
        def request(self, *a, **k):
            raise RuntimeError("ping down")

    tracked = sync_sdk._Tracked(FailingTransport())  # type: ignore[arg-type]
    tracked._last = sync_sdk._now() - 10.0
    ka = sync_sdk._Keepalive(
        url="https://example.invalid/ping",
        headers={},
        every=5.0,
        tracked=tracked,
        transport=FailingTransport(),  # type: ignore[arg-type]
    )
    assert ka.tick() is False
    assert (tracked.quiet_for() or 0.0) < 1.0

    # Injected RequestsTransport gets its own ping transport instead of sharing requests.Session across threads.
    seen_transports: list[object] = []
    orig_ka = sync_sdk._Keepalive

    class CaptureKeepalive(orig_ka):  # type: ignore[misc]
        def __init__(self, **kw):
            seen_transports.append(kw["transport"])
            super().__init__(**kw)

        def start(self) -> None:
            return None

    monkeypatch.setattr(sync_sdk, "_Keepalive", CaptureKeepalive)
    injected = sync_sdk.RequestsTransport()
    try:
        # Patch injected.request/stream to delegate to Service without touching network.
        svc = Service()
        injected.request = svc.request  # type: ignore[method-assign]
        injected.stream = svc.stream  # type: ignore[method-assign]
        with episode(ENV, index=0, transport=injected, keepalive_seconds=5.0, **KEYS):
            pass
    finally:
        injected.close()
    assert len(seen_transports) == 1 and seen_transports[0] is not injected


def test_drop_reason_narrows_transport_and_coded_5xx() -> None:
    """R5-B1: config/TLS/proxy errors and coded 503s (e.g. rl_admissions_closed) raise; only transient drops drop."""
    import httpx
    import requests
    from fi.alk.trainer import TrainerError, drop_reason

    for non_transient in (
        requests.exceptions.MissingSchema("no scheme"),
        requests.exceptions.InvalidURL("bad url"),
        requests.exceptions.InvalidHeader("bad header"),
        requests.exceptions.SSLError("bad cert"),
        requests.exceptions.ProxyError("bad proxy"),
        httpx.UnsupportedProtocol("bad proto"),
        httpx.LocalProtocolError("local proto"),
        httpx.ProxyError("bad proxy"),
        TrainerError("admissions closed", code="rl_admissions_closed", status=503),
        TrainerError("stage failed", code="sandbox_stage_failed", status=503),
    ):
        assert drop_reason(non_transient) is None, type(non_transient)

    req = httpx.Request("GET", "https://example.invalid")
    for transient in (
        requests.exceptions.Timeout("timeout"),
        requests.exceptions.ConnectionError("reset"),
        requests.exceptions.ChunkedEncodingError("chunked"),
        httpx.ReadTimeout("read timeout", request=req),
        httpx.ConnectError("connect", request=req),
        httpx.ReadError("read", request=req),
        httpx.WriteError("write", request=req),
        httpx.RemoteProtocolError("remote", request=req),
        TrainerError("bad gateway", status=502),
        TrainerError("unavailable", code="", status=503),
        TrainerError("server error", code="server_error", status=504),
    ):
        assert drop_reason(transient) == "transport_error", type(transient)


def test_keepalive_validated_before_opening_session() -> None:
    """R5-N1: keepalive_seconds <= 0 fails before /create_session is called."""

    class NeverCalled:
        def request(self, *a, **k):
            raise AssertionError("request should not be called")

        def stream(self, *a, **k):
            raise AssertionError("stream should not be called")

    with pytest.raises(ValueError, match="keepalive_seconds"):
        with episode(
            ENV, index=0, transport=NeverCalled(), keepalive_seconds=0, **KEYS
        ):
            pass

    async def bad_async() -> None:
        async with async_episode(
            ENV, index=0, transport=NeverCalled(), keepalive_seconds=-5, **KEYS
        ):
            pass

    with pytest.raises(ValueError, match="keepalive_seconds"):
        asyncio.run(bad_async())


def test_refuse_stream_parses_coded_503_and_uncoded_502_and_500() -> None:
    """R8-B1: _refuse_stream drops uncoded/server_error 500 & 502 as transport_error, while coded 500/503 and 501 raise."""
    with pytest.raises(TrainerError) as closed:
        sync_sdk._refuse_stream(
            503, '{"error": "rl_admissions_closed", "message": "admissions closed"}'
        )
    assert not isinstance(closed.value, ActionAmbiguous)
    assert (closed.value.code, closed.value.status) == ("rl_admissions_closed", 503)
    assert drop_reason(closed.value) is None

    with pytest.raises(TrainerError) as gw:
        sync_sdk._refuse_stream(502, '{"detail": "bad gateway"}')
    assert not isinstance(gw.value, ActionAmbiguous)
    assert gw.value.status == 502
    assert drop_reason(gw.value) == "transport_error"

    for body_text in (
        "internal server error",
        "<html><body>500 Internal Server Error</body></html>",
        '{"error": "server_error", "message": "upstream blip"}',
    ):
        with pytest.raises(TrainerError) as srv:
            sync_sdk._refuse_stream(500, body_text)
        assert not isinstance(srv.value, ActionAmbiguous)
        assert srv.value.status == 500
        assert drop_reason(srv.value) == "transport_error"

    with pytest.raises(TrainerError) as coded_500:
        sync_sdk._refuse_stream(500, '{"error": "internal_bug", "message": "boom"}')
    assert not isinstance(coded_500.value, ActionAmbiguous)
    assert (coded_500.value.code, coded_500.value.status) == ("internal_bug", 500)
    assert drop_reason(coded_500.value) is None

    with pytest.raises(TrainerError) as not_impl:
        sync_sdk._refuse_stream(501, "not implemented")
    assert not isinstance(not_impl.value, ActionAmbiguous)
    assert not_impl.value.status == 501
    assert drop_reason(not_impl.value) is None


def test_stream_transport_errors_sync_and_async(monkeypatch) -> None:
    """R2: streaming config/TLS errors raise TrainerError; /create_session transient errors drop as transport_error."""
    import httpx
    import requests

    from fi.alk.trainer_async import HttpxAsyncTransport

    sync_transport = sync_sdk.RequestsTransport()
    for fatal_exc in (
        requests.exceptions.MissingSchema("no scheme"),
        requests.exceptions.SSLError("bad cert"),
    ):
        monkeypatch.setattr(
            sync_transport._session,
            "request",
            lambda *a, exc=fatal_exc, **k: (_ for _ in ()).throw(exc),
        )
        with pytest.raises(TrainerError) as caught:
            list(
                sync_transport.stream(
                    "POST", "https://example.invalid/create_session", headers={}
                )
            )
        assert not isinstance(caught.value, ActionAmbiguous)
        assert drop_reason(caught.value) is None

    monkeypatch.setattr(
        sync_transport._session,
        "request",
        lambda *a, **k: (_ for _ in ()).throw(
            requests.exceptions.ConnectionError("refused")
        ),
    )
    with pytest.raises(requests.exceptions.ConnectionError) as sync_conn:
        list(
            sync_transport.stream(
                "POST", "https://example.invalid/create_session", headers={}
            )
        )
    assert drop_reason(sync_conn.value) == "transport_error"

    async def check_async() -> None:
        class _StreamErrClient:
            def __init__(self, exc: BaseException) -> None:
                self._exc = exc

            def stream(self, *a, **k):
                raise self._exc

            async def aclose(self) -> None:
                pass

        for fatal_exc in (httpx.UnsupportedProtocol("bad proto"),):
            transport = HttpxAsyncTransport(client=_StreamErrClient(fatal_exc))  # type: ignore[arg-type]
            with pytest.raises(TrainerError) as caught:
                async for _ in transport.stream(
                    "POST", "https://example.invalid/create_session", headers={}
                ):
                    pass
            assert not isinstance(caught.value, ActionAmbiguous)
            assert drop_reason(caught.value) is None

        req = httpx.Request("POST", "https://example.invalid/create_session")
        connect_exc = httpx.ConnectError("refused", request=req)
        transport = HttpxAsyncTransport(client=_StreamErrClient(connect_exc))  # type: ignore[arg-type]
        with pytest.raises(httpx.ConnectError) as async_conn:
            async for _ in transport.stream(
                "POST", "https://example.invalid/create_session", headers={}
            ):
                pass
        assert drop_reason(async_conn.value) == "transport_error"

    asyncio.run(check_async())


def test_async_episode_sends_label_headers() -> None:
    class _HeaderService(Service):
        def __init__(self) -> None:
            super().__init__()
            self.stream_headers: list[tuple[str, dict[str, str]]] = []

        def stream(self, method: str, url: str, *, headers: Mapping[str, str], json_body: Any = None):
            self.stream_headers.append((url, dict(headers)))
            return super().stream(method, url, headers=headers, json_body=json_body)

    inner = _HeaderService()
    fake = AsyncService(inner)

    async def go() -> None:
        async with async_episode(
            ENV,
            index=0,
            training_run="async-run",
            round=7,
            checkpoint="step-7",
            transport=fake,
            keepalive_seconds=None,
            **KEYS,
        ) as ep:
            await ep.finish()

    _run(go())
    create_session = [hdrs for url, hdrs in inner.stream_headers if url.endswith("/create_session")][0]
    assert create_session["X-FI-Training-Run"] == "async-run"
    assert create_session["X-FI-Round"] == "7"
    assert create_session["X-FI-Checkpoint"] == "step-7"


def test_u54_async_episode_weighted_reward_opt_in_and_plain() -> None:
    from fi.alk.trainer import WEIGHTED_REWARD_HEADER, WEIGHTED_REWARD_V1

    class _CaptureService(Service):
        def __init__(self) -> None:
            super().__init__()
            self.stream_headers: list[tuple[str, dict[str, str]]] = []
            self.req_headers: list[tuple[str, dict[str, str], Any]] = []

        def stream(self, method: str, url: str, *, headers: Mapping[str, str], json_body: Any = None):
            self.stream_headers.append((url, dict(headers)))
            return super().stream(method, url, headers=headers, json_body=json_body)

        def request(self, method: str, url: str, *, headers: Mapping[str, str], json_body: Any = None):
            self.req_headers.append((url, dict(headers), json_body))
            return super().request(method, url, headers=headers, json_body=json_body)

    # Opt-in
    inner_opt = _CaptureService()

    async def run_opt() -> None:
        async with async_episode(
            ENV,
            index=0,
            weighted_reward=WEIGHTED_REWARD_V1,
            transport=AsyncService(inner_opt),
            keepalive_seconds=None,
            **KEYS,
        ) as ep:
            await ep.finish()

    _run(run_opt())
    cs = [h for u, h in inner_opt.stream_headers if u.endswith("/create_session")][0]
    cr_hdr, cr_body = [(h, b) for u, h, b in inner_opt.req_headers if u.endswith("/create")][0]
    assert cs[WEIGHTED_REWARD_HEADER] == WEIGHTED_REWARD_V1
    assert cr_hdr[WEIGHTED_REWARD_HEADER] == WEIGHTED_REWARD_V1
    assert cr_body["weighted_reward"] == WEIGHTED_REWARD_V1

    # Plain
    inner_plain = _CaptureService()

    async def run_plain() -> None:
        async with async_episode(
            ENV,
            index=0,
            transport=AsyncService(inner_plain),
            keepalive_seconds=None,
            **KEYS,
        ) as ep:
            await ep.finish()

    _run(run_plain())
    assert all(WEIGHTED_REWARD_HEADER not in h for _, h in inner_plain.stream_headers)
    plain_cr_hdr, plain_cr_body = [
        (h, b) for u, h, b in inner_plain.req_headers if u.endswith("/create")
    ][0]
    assert WEIGHTED_REWARD_HEADER not in plain_cr_hdr
    assert "weighted_reward" not in plain_cr_body
