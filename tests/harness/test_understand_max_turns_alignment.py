"""Tests for aligning understand.reading_settings max_turns with configured call limits."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from fi.alk.harness import agent_reading, understand


def _job(*, generic: bool = False) -> SimpleNamespace:
    return SimpleNamespace(
        metadata={"generic_harness_v1": True} if generic else {},
        agent=None,
        source=None,
    )


def test_reading_settings_uses_default_floors_without_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(understand.READING_CALL_LIMIT_ENV, raising=False)
    monkeypatch.delenv(understand.HOSTED_READING_CALL_LIMIT_ENV, raising=False)
    assert understand.reading_settings(_job(generic=True))["max_turns"] == 140
    assert understand.reading_settings(_job(generic=False))["max_turns"] == 70


@pytest.mark.parametrize(
    "env_name",
    [understand.HOSTED_READING_CALL_LIMIT_ENV, understand.READING_CALL_LIMIT_ENV],
)
def test_reading_settings_lifts_max_turns_from_configured_call_limit(
    monkeypatch: pytest.MonkeyPatch, env_name: str
) -> None:
    monkeypatch.delenv(understand.READING_CALL_LIMIT_ENV, raising=False)
    monkeypatch.delenv(understand.HOSTED_READING_CALL_LIMIT_ENV, raising=False)
    monkeypatch.setenv(env_name, "500")
    assert understand.reading_settings(_job(generic=True))["max_turns"] == 500
    assert understand.reading_settings(_job(generic=False))["max_turns"] == 500


def test_reading_settings_prefers_reading_env_over_hosted_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(understand.READING_CALL_LIMIT_ENV, "250")
    monkeypatch.setenv(understand.HOSTED_READING_CALL_LIMIT_ENV, "500")
    assert understand.reading_settings(_job(generic=True))["max_turns"] == 250


def test_reading_settings_keeps_default_floor_for_lower_or_invalid_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(understand.READING_CALL_LIMIT_ENV, raising=False)
    monkeypatch.setenv(understand.HOSTED_READING_CALL_LIMIT_ENV, "40")
    assert understand.reading_settings(_job(generic=True))["max_turns"] == 140
    assert understand.reading_settings(_job(generic=False))["max_turns"] == 70

    for bad in ("not-a-number", "0", "-10"):
        monkeypatch.setenv(understand.HOSTED_READING_CALL_LIMIT_ENV, bad)
        assert understand.reading_settings(_job(generic=True))["max_turns"] == 140


def test_agent_reading_call_limit_falls_back_to_hosted_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(agent_reading.CALL_LIMIT_ENV, raising=False)
    monkeypatch.setenv(agent_reading.HOSTED_CALL_LIMIT_ENV, "500")
    assert agent_reading.call_limit_setting() == 500

    monkeypatch.setenv(agent_reading.CALL_LIMIT_ENV, "240")
    assert agent_reading.call_limit_setting() == 240
