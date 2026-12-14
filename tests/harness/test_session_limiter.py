"""Tests for cloud browser SessionLimiter concurrency and create-rate controls."""

from __future__ import annotations

import threading
import time

import pytest

from fi.alk.harness.cloud_browser import (
    DEFAULT_PROVIDER_LIMITS,
    SessionLimiter,
    get_session_limiter,
    reset_session_limiters,
)
from fi.alk.harness.job import FailureDomain
from fi.alk.harness.process_runtime import ProcessRuntimeError


@pytest.fixture(autouse=True)
def _clean_limiters():
    reset_session_limiters()
    yield
    reset_session_limiters()


def test_concurrency_cap_blocks_times_out_and_frees_on_release() -> None:
    limiter = SessionLimiter(max_concurrent=2, max_creates_per_minute=600.0)

    limiter.acquire(timeout=0.1)
    limiter.acquire(timeout=0.1)

    with pytest.raises(ProcessRuntimeError) as raised:
        limiter.acquire(timeout=0.05)
    assert raised.value.stage == "browser"
    assert raised.value.code == "provider_capacity_timeout"
    assert raised.value.domain is FailureDomain.INFRASTRUCTURE

    limiter.release()
    limiter.acquire(timeout=0.1)
    limiter.release()
    limiter.release()


def test_release_unblocks_waiting_thread() -> None:
    limiter = SessionLimiter(max_concurrent=1, max_creates_per_minute=600.0)
    limiter.acquire(timeout=0.1)

    acquired = threading.Event()
    errors: list[Exception] = []

    def _worker() -> None:
        try:
            limiter.acquire(timeout=2.0)
            acquired.set()
            limiter.release()
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    thread = threading.Thread(target=_worker)
    thread.start()
    time.sleep(0.05)
    assert not acquired.is_set()

    limiter.release()
    thread.join(timeout=2.0)
    assert not errors
    assert acquired.is_set()


def test_token_bucket_rate_limit_and_refill_without_leaking_semaphore() -> None:
    now = [100.0]
    sleeps: list[float] = []

    def fake_clock() -> float:
        return now[0]

    def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now[0] += seconds

    # Burst of 2 tokens, refill rate = 2 / 60s = 1 token per 30s.
    limiter = SessionLimiter(
        max_concurrent=2,
        max_creates_per_minute=2.0,
        clock=fake_clock,
        sleep=fake_sleep,
    )

    limiter.acquire(timeout=1.0)
    limiter.release()
    limiter.acquire(timeout=1.0)
    limiter.release()

    # 3rd create needs 30s, exceeds timeout=5s -> fails loud AND releases semaphore.
    with pytest.raises(ProcessRuntimeError) as raised:
        limiter.acquire(timeout=5.0)
    assert raised.value.code == "provider_capacity_timeout"
    assert raised.value.domain is FailureDomain.INFRASTRUCTURE

    # With timeout=35s, limiter sleeps 30s until 1 token refills and succeeds.
    limiter.acquire(timeout=35.0)
    assert len(sleeps) == 1
    assert sleeps[0] == pytest.approx(30.0)
    limiter.release()

    # Verify both concurrency slots remain intact (zero semaphore leak on timeout).
    now[0] += 120.0
    limiter.acquire(timeout=0.1)
    limiter.acquire(timeout=0.1)
    limiter.release()
    limiter.release()


def test_get_session_limiter_defaults_and_singleton_scoping() -> None:
    for provider, (expected_conc, expected_rate) in DEFAULT_PROVIDER_LIMITS.items():
        limiter = get_session_limiter(provider, "ALIAS_A")
        assert limiter.max_concurrent == expected_conc
        assert limiter.max_creates_per_minute == expected_rate
        assert get_session_limiter(provider, "ALIAS_A") is limiter
        assert get_session_limiter(provider, "ALIAS_B") is not limiter


def test_get_session_limiter_env_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ALK_REMOTE_BROWSER_MAX_CONCURRENT_BROWSERBASE", "12")
    monkeypatch.setenv("ALK_REMOTE_BROWSER_CREATES_PER_MIN_BROWSERBASE", "25")
    monkeypatch.setenv("ALK_REMOTE_BROWSER_MAX_CONCURRENT_REMOTE_CDP", "4")
    monkeypatch.setenv("ALK_REMOTE_BROWSER_CREATES_PER_MIN_REMOTE_CDP", "120")

    bb = get_session_limiter("browserbase", "BB_KEY")
    assert bb.max_concurrent == 12
    assert bb.max_creates_per_minute == 25.0

    cdp = get_session_limiter("remote_cdp", "CDP_KEY")
    assert cdp.max_concurrent == 4
    assert cdp.max_creates_per_minute == 120.0


def test_invalid_limiter_arguments_fail_loud() -> None:
    with pytest.raises(ValueError, match="max_concurrent"):
        SessionLimiter(max_concurrent=0, max_creates_per_minute=10.0)
    with pytest.raises(ValueError, match="max_creates_per_minute"):
        SessionLimiter(max_concurrent=1, max_creates_per_minute=0.0)
