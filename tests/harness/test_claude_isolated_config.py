"""Tests for Claude backend nonessential-traffic suppression and isolated config dir."""

from __future__ import annotations

import asyncio
from pathlib import Path

from fi.alk.harness.backends.claude import ClaudeBackend
from fi.alk.harness.backends.protocol import ConversationContext, SessionSpec


def _make_spec(config_dir: str | None = None, *, with_conversation: bool = False) -> SessionSpec:
    conversation = (
        ConversationContext(session_id="sess-1", config_dir=config_dir)
        if with_conversation
        else None
    )
    return SessionSpec(
        model="claude-sonnet-4-6",
        system_prompt="test prompt",
        root_dir="/tmp",
        conversation=conversation,
    )


def test_claude_backend_always_sets_disable_nonessential_traffic(monkeypatch):
    monkeypatch.setattr(
        "fi.alk.harness.config.provider_env",
        lambda model: {"CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "0"},
    )
    session = ClaudeBackend().create(_make_spec())
    try:
        assert session._options.env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] == "1"
    finally:
        asyncio.run(session.stop())


def test_claude_backend_creates_and_cleans_up_isolated_config_dir(monkeypatch):
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setattr("fi.alk.harness.config.provider_env", lambda model: {})
    session = ClaudeBackend().create(_make_spec())
    config_dir = session._options.env.get("CLAUDE_CONFIG_DIR")
    assert config_dir is not None
    assert Path(config_dir).is_dir()

    asyncio.run(session.stop())
    assert not Path(config_dir).exists()


def test_claude_backend_preserves_caller_config_dir_on_stop(tmp_path, monkeypatch):
    monkeypatch.setattr("fi.alk.harness.config.provider_env", lambda model: {})
    caller_dir = tmp_path / "caller-claude-config"
    caller_dir.mkdir()
    session = ClaudeBackend().create(
        _make_spec(config_dir=str(caller_dir), with_conversation=True)
    )
    assert session._options.env["CLAUDE_CONFIG_DIR"] == str(caller_dir)

    asyncio.run(session.stop())
    assert caller_dir.is_dir()


def test_claude_backend_preserves_env_config_dir_on_stop(tmp_path, monkeypatch):
    env_dir = tmp_path / "env-claude-config"
    env_dir.mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(env_dir))
    monkeypatch.setattr("fi.alk.harness.config.provider_env", lambda model: {})
    session = ClaudeBackend().create(_make_spec())
    assert "CLAUDE_CONFIG_DIR" not in session._options.env

    asyncio.run(session.stop())
    assert env_dir.is_dir()
