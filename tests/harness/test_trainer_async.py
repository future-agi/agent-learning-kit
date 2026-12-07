"""The async trainer SDK and the SDK changes it brought: parity with the sync client, closing under cancellation,
many sessions on one loop, the keepalive, and which failures drop a sample rather than stop a run."""

from __future__ import annotations

import asyncio
import time
import warnings

import pytest
from trainer_fakes import KEYS, TERMINAL, AsyncService, Service

from fi.alk import trainer as sync_sdk
from fi.alk import trainer_async
from fi.alk.trainer import ActionAmbiguous, CapacityFull, TrainerError, drop_reason, episode
from fi.alk.trainer_async import async_episode, async_tasks

ENV = "retail@retail_base"


def _run(coro):
    return asyncio.run(coro)


# --- parity --------------------------------------------------------------------------------------------------------


def test_async_and_sync_send_the_same_calls_and_read_the_same_result() -> None:
    sync_service = Service(reward=1.0)
    with episode(ENV, index=0, transport=sync_service, keepalive_seconds=None, **KEYS) as ep:
        ep.call("refund", order_id="ORD-1")
        sync_result = ep.finish()

    async def go():
        async with async_episode(ENV, index=0, transport=AsyncService(service), keepalive_seconds=None, **KEYS) as ep:
            await ep.call("refund", order_id="ORD-1")
            return await ep.finish()

    service = Service(reward=1.0)
    async_result = _run(go())
    assert async_result == sync_result
    assert service.paths() == sync_service.paths()
    assert service.paths()[-2:] == ["delete", "delete_session"]


def test_an_ungraded_async_trial_has_no_reward_not_a_zero() -> None:
    async def go():
        async with async_episode(ENV, index=0, transport=AsyncService(Service(reward=None, graded=False)),
                                 keepalive_seconds=None, **KEYS) as ep:
            return await ep.finish()

    result = _run(go())
    assert result.reward is None and result.usable is False


def test_terminal_tool_is_public_and_read_from_the_listing() -> None:
    with episode(ENV, index=0, transport=Service(), keepalive_seconds=None, **KEYS) as ep:
        assert ep.terminal_tool == TERMINAL


def test_async_tasks_lists_handles() -> None:
    assert _run(async_tasks(ENV, transport=AsyncService(), **KEYS)) == ["h1", "h2"]


# --- closing survives cancellation ---------------------------------------------------------------------------------


def test_a_rollout_cancelled_mid_call_still_releases_episode_and_session() -> None:
    fake = AsyncService()

    async def go():
        fake.hold["/call"] = asyncio.Event()  # the call never answers

        async def rollout():
            async with async_episode(ENV, index=0, transport=fake, keepalive_seconds=None, **KEYS) as ep:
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
            async with async_episode(ENV, index=0, transport=fake, keepalive_seconds=None, **KEYS) as ep:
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
    assert fake.inner.paths()[-2:] == ["delete", "delete_session"], "the shielded close must finish both calls"


# --- many sessions on one loop -------------------------------------------------------------------------------------


def test_twenty_concurrent_episodes_on_one_loop_each_open_and_close_once() -> None:
    service = Service()

    async def one(i: int):
        async with async_episode(ENV, index=i, transport=AsyncService(service), keepalive_seconds=None, **KEYS) as ep:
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
        async with async_episode(ENV, index=0, transport=AsyncService(service), keepalive_seconds=0.05, **KEYS):
            await asyncio.sleep(0.3)

    _run(go())
    assert service.paths().count("ping") >= 2

    busy = AsyncService()

    async def busy_go():
        busy.hold["/call"] = asyncio.Event()
        async with async_episode(ENV, index=0, transport=busy, keepalive_seconds=0.05, **KEYS) as ep:
            call = asyncio.ensure_future(ep.call("refund", order_id="ORD-1"))
            await asyncio.sleep(0.3)
            busy.hold["/call"].set()
            await call

    _run(busy_go())
    assert busy.inner.paths().count("ping") == 0, "a call in flight already keeps the session alive"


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


def test_giving_up_on_the_org_session_cap_raises_rl_session_limit_sync_and_async(monkeypatch) -> None:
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
        async with async_episode(ENV, index=0, transport=AsyncService(service), keepalive_seconds=None, **KEYS):
            pass

    with pytest.raises(TrainerError) as async_error:
        _run(go())
    assert async_error.value.code == "rl_session_limit"
    assert drop_reason(async_error.value) == "rl_session_limit"


def test_a_boot_that_never_finishes_is_not_reported_as_the_session_cap(monkeypatch) -> None:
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
        (TrainerError("other", status=400), None),
        (ValueError("bug"), None),
    ],
)
def test_which_failures_drop_a_sample(error, reason) -> None:
    assert drop_reason(error) == reason


def test_a_410_on_a_call_stream_keeps_its_code_and_status() -> None:
    with pytest.raises(TrainerError) as error:
        sync_sdk._refuse_stream(410, '{"error": "session_expired", "message": "idle"}')
    assert (error.value.code, error.value.status) == ("session_expired", 410)
    with pytest.raises(ActionAmbiguous):
        sync_sdk._refuse_stream(502, "bad gateway")


def test_the_connection_pool_an_episode_opens_is_closed_however_it_ends(monkeypatch) -> None:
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
        async with async_episode(ENV, index=0, transport=AsyncService(), keepalive_seconds=None, **KEYS) as ep:
            return await ep.finish()

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        assert _run(go()).usable
