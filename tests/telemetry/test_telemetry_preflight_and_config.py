"""Tests for collector reachability preflight, interrupt propagation, and secret_key handling."""

from __future__ import annotations

import os
from unittest.mock import patch

import pytest

from fi.alk import config as alk_config
from fi.alk.telemetry import RunRecorder, _emit, _run


def test_keyed_emit_propagates_keyboard_interrupt_and_system_exit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("ALK_TELEMETRY_DISABLED", raising=False)
    for exc_cls in (KeyboardInterrupt, SystemExit):
        with (
            patch.object(_emit, "_build_provider", side_effect=exc_cls("stop")),
            pytest.raises(exc_cls),
        ):
            _emit.keyed_emit(
                span_name="alk.run",
                root_attrs={"kind": "eval", "name": "demo"},
                project_name="agent-learning",
                headers={"X-Api-Key": "k", "X-Secret-Key": "s"},
            )


def test_from_env_and_configure_do_not_default_secret_key_to_api_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for key in (
        "FI_API_KEY",
        "FUTURE_AGI_API_KEY",
        "AGENT_LEARNING_API_KEY",
        "FI_SECRET_KEY",
        "FUTURE_AGI_SECRET_KEY",
        "AGENT_LEARNING_SECRET_KEY",
    ):
        monkeypatch.delenv(key, raising=False)

    env_cfg = alk_config.AgentLearningConfig.from_env({"FI_API_KEY": "only-api-key"})
    assert env_cfg.api_key == "only-api-key"
    assert env_cfg.secret_key is None

    saved = alk_config._CONFIG
    try:
        monkeypatch.setattr(alk_config, "_CONFIG", alk_config.AgentLearningConfig())
        cfg = alk_config.configure(api_key="only-api-key")
        assert cfg.api_key == "only-api-key"
        assert cfg.secret_key is None
        assert os.environ.get("FI_API_KEY") == "only-api-key"
        assert "FI_SECRET_KEY" not in os.environ
        assert "AGENT_LEARNING_SECRET_KEY" not in os.environ
        assert "FUTURE_AGI_SECRET_KEY" not in os.environ
    finally:
        monkeypatch.setattr(alk_config, "_CONFIG", saved)


def test_finalize_defers_when_collector_unreachable_without_calling_keyed_emit(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    monkeypatch.setenv("ALK_LEDGER_DIR", str(tmp_path))
    monkeypatch.setenv("ALK_TELEMETRY", "auto")
    monkeypatch.setenv("FI_API_KEY", "api-k")
    monkeypatch.setenv("FI_SECRET_KEY", "sec-k")

    rec = RunRecorder(kind="eval", name="demo")
    with (
        patch(
            "fi.alk.telemetry._sync._collector_reachable",
            return_value=(False, "tcp_refused"),
        ) as reach,
        patch("fi.alk.telemetry._emit.keyed_emit") as emit_mock,
    ):
        summary = _run._finalize(rec, project_name="demo-proj")

    reach.assert_called_once()
    emit_mock.assert_not_called()
    assert summary.status == "deferred"
    assert summary.reason == "tcp_refused"


def test_finalize_with_api_key_only_stays_local_and_reports_set_fi_secret_key(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("ALK_LEDGER_DIR", str(tmp_path))
    monkeypatch.setenv("ALK_TELEMETRY", "auto")
    monkeypatch.setenv("FI_API_KEY", "api-k")
    for key in ("FI_SECRET_KEY", "FUTURE_AGI_SECRET_KEY", "AGENT_LEARNING_SECRET_KEY"):
        monkeypatch.delenv(key, raising=False)

    rec = RunRecorder(kind="eval", name="demo")
    with patch("fi.alk.telemetry._emit.keyed_emit") as emit_mock:
        summary = _run._finalize(rec, project_name="demo-proj")

    emit_mock.assert_not_called()
    assert summary.status == "local"
    _run._log_summary(summary)
    captured = capsys.readouterr()
    assert "FI_SECRET_KEY" in captured.err


def test_finalize_with_reachable_collector_and_both_keys_calls_keyed_emit(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    monkeypatch.setenv("ALK_LEDGER_DIR", str(tmp_path))
    monkeypatch.setenv("ALK_TELEMETRY", "auto")
    monkeypatch.setenv("FI_API_KEY", "api-k")
    monkeypatch.setenv("FI_SECRET_KEY", "sec-k")

    rec = RunRecorder(kind="eval", name="demo")
    with (
        patch("fi.alk.telemetry._sync._collector_reachable", return_value=(True, "")),
        patch(
            "fi.alk.telemetry._emit.keyed_emit",
            return_value={"status": "synced", "trace_id": "abc123", "reason": None},
        ) as emit_mock,
        patch(
            "fi.alk.telemetry._url.build_dashboard_url",
            return_value={"url": "https://app.example/t/abc123", "kind": "deep_link"},
        ),
    ):
        summary = _run._finalize(rec, project_name="demo-proj")

    emit_mock.assert_called_once()
    assert summary.status == "synced"
    assert summary.trace_id == "abc123"
