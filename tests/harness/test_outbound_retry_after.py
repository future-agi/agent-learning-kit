"""Tests for 120s Retry-After cap and jittered backoff in outbound._perform_with_retry."""

from __future__ import annotations

from fi.alk.harness.outbound import (
    ChannelError,
    ChannelOutcome,
    RetryPolicy,
    TransportResponse,
    _perform_with_retry,
)


def _ok_after(responses: list[TransportResponse]):
    idx = 0

    def _perform(_attempt: int) -> TransportResponse:
        nonlocal idx
        resp = responses[idx]
        idx += 1
        return resp

    return _perform


def test_retry_after_honored_up_to_120s_on_429_and_503() -> None:
    for status_code, retry_after in ((429, "60"), (503, "120")):
        sleeps: list[float] = []
        perform = _ok_after(
            [
                TransportResponse(
                    status_code,
                    {
                        "error": "rate_limited",
                        "message": "slow down",
                        "retryable": True,
                    },
                    {"Retry-After": retry_after},
                ),
                TransportResponse(200, {"ok": True}, {}),
            ]
        )
        resp, err = _perform_with_retry(
            perform,
            retry_policy=RetryPolicy(),
            sleep=sleeps.append,
            rng=lambda: 1.0,
        )
        assert err is None
        assert resp is not None and resp.status_code == 200
        assert sleeps == [float(retry_after)]


def test_retry_after_above_cap_clamps_to_max_retry_after_seconds() -> None:
    sleeps: list[float] = []
    perform = _ok_after(
        [
            TransportResponse(
                429,
                {"error": "rate_limited", "message": "slow down", "retryable": True},
                {"Retry-After": "86400"},
            ),
            TransportResponse(200, {"ok": True}, {}),
        ]
    )
    resp, err = _perform_with_retry(
        perform,
        retry_policy=RetryPolicy(),
        sleep=sleeps.append,
        rng=lambda: 1.0,
    )
    assert err is None
    assert resp is not None and resp.status_code == 200
    assert sleeps == [120.0]

    custom_sleeps: list[float] = []
    resp2, err2 = _perform_with_retry(
        _ok_after(
            [
                TransportResponse(
                    503,
                    {"error": "unavailable", "message": "busy", "retryable": True},
                    {"Retry-After": "90"},
                ),
                TransportResponse(200, {"ok": True}, {}),
            ]
        ),
        retry_policy=RetryPolicy(max_retry_after_seconds=45.0),
        sleep=custom_sleeps.append,
        rng=lambda: 1.0,
    )
    assert err2 is None
    assert resp2 is not None and resp2.status_code == 200
    assert custom_sleeps == [45.0]


def test_retry_after_applies_jitter_across_concurrent_clients() -> None:
    sleeps_by_rng: list[float] = []
    for rng_val in (0.0, 0.5, 1.0):
        sleeps: list[float] = []
        perform = _ok_after(
            [
                TransportResponse(
                    429,
                    {
                        "error": "rate_limited",
                        "message": "slow down",
                        "retryable": True,
                    },
                    {"Retry-After": "30"},
                ),
                TransportResponse(200, {"ok": True}, {}),
            ]
        )
        resp, err = _perform_with_retry(
            perform,
            retry_policy=RetryPolicy(),
            sleep=sleeps.append,
            rng=lambda v=rng_val: v,
        )
        assert err is None
        assert resp is not None and resp.status_code == 200
        assert len(sleeps) == 1
        assert 30.0 <= sleeps[0] <= 35.0
        sleeps_by_rng.append(sleeps[0])

    assert sleeps_by_rng[0] > sleeps_by_rng[1] > sleeps_by_rng[2] == 30.0


def test_computed_backoff_without_retry_after_stays_capped_at_15s_and_respects_deadline() -> (
    None
):
    sleeps: list[float] = []
    perform = _ok_after(
        [
            TransportResponse(503, {"error": "unavailable", "message": "busy"}, {}),
            TransportResponse(503, {"error": "unavailable", "message": "busy"}, {}),
            TransportResponse(503, {"error": "unavailable", "message": "busy"}, {}),
            TransportResponse(503, {"error": "unavailable", "message": "busy"}, {}),
            TransportResponse(503, {"error": "unavailable", "message": "busy"}, {}),
            TransportResponse(200, {"ok": True}, {}),
        ]
    )
    resp, err = _perform_with_retry(
        perform,
        retry_policy=RetryPolicy(),
        sleep=sleeps.append,
        rng=lambda: 1.0,
    )
    assert err is None
    assert resp is not None and resp.status_code == 200
    assert sleeps == [1.0, 2.0, 4.0, 8.0, 15.0]

    bounded_sleeps: list[float] = []
    ticks = iter([100.0, 100.0, 102.0])
    resp2, err2 = _perform_with_retry(
        _ok_after(
            [
                TransportResponse(
                    429,
                    {
                        "error": "rate_limited",
                        "message": "slow down",
                        "retryable": True,
                    },
                    {"Retry-After": "60"},
                ),
                TransportResponse(200, {"ok": True}, {}),
            ]
        ),
        retry_policy=RetryPolicy(),
        sleep=bounded_sleeps.append,
        rng=lambda: 1.0,
        deadline=105.0,
        now=lambda: next(ticks),
    )
    assert isinstance(err2, ChannelError) or err2 is None
    if err2 is None:
        assert resp2 is not None and resp2.status_code == 200
    else:
        assert err2.outcome is ChannelOutcome.RETRYABLE
    assert bounded_sleeps == [5.0]
