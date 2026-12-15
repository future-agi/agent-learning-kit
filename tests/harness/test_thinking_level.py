import pytest

from fi.alk.harness import config, hosted_entrypoint, observability, secrets
from fi.alk.harness.backends import vertex_gemini


def test_thinking_level_forwarded_only_for_gemini_4_models(monkeypatch):
    monkeypatch.setenv("ALK_HARNESS_THINKING_LEVEL", "low")
    assert config.thinking_level("gemini-4-flash") == "LOW"
    assert config.thinking_level("vertex_ai/gemini-4-pro") == "LOW"
    assert config.thinking_level("google/gemini-4-neon-medium") == "LOW"

    # Non-gemini-4 models must NOT receive a Gemini 4 thinking level
    assert config.thinking_level("gemini-3.8-flash") is None
    assert config.thinking_level("gemini-2.5-pro") is None
    assert config.thinking_level("claude-sonnet-4-6") is None


def test_thinking_level_unset_or_invalid_returns_none(monkeypatch):
    monkeypatch.delenv("ALK_HARNESS_THINKING_LEVEL", raising=False)
    assert config.thinking_level("gemini-4-flash") is None

    monkeypatch.setenv("ALK_HARNESS_THINKING_LEVEL", "invalid-level")
    assert config.thinking_level("gemini-4-flash") is None

    for valid in ("minimal", "LOW", "Medium", "high"):
        monkeypatch.setenv("ALK_HARNESS_THINKING_LEVEL", valid)
        assert config.thinking_level("gemini-4-flash") == valid.upper()


def test_vertex_gemini_generate_content_config_forwards_thinking_level_for_gemini_4_only(monkeypatch):
    monkeypatch.setenv("ALK_HARNESS_THINKING_LEVEL", "medium")
    cfg = vertex_gemini._generate_content_config("gemini-4-flash")
    assert cfg is not None
    assert cfg.thinking_config is not None
    assert str(cfg.thinking_config.thinking_level).upper().endswith("MEDIUM")

    assert vertex_gemini._generate_content_config("gemini-3.8-flash") is None


def test_runner_env_allowlists_include_thinking_level():
    assert "ALK_HARNESS_THINKING_LEVEL" in hosted_entrypoint._SIMULATOR_SECRET_ALIASES
    assert "ALK_HARNESS_THINKING_LEVEL" in observability.NON_SECRET_SETTINGS
    # secrets.py child-env preservation keeps ALK_HARNESS_THINKING_LEVEL
    assert "ALK_HARNESS_THINKING_LEVEL" in secrets.WORKER_ENVIRONMENT_NAMES
