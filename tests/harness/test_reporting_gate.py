import os

import pytest

from fi.alk import _mode
from fi.alk.harness import cli, observability, platform
from fi.alk.harness.run import platform_evals
from fi.alk.telemetry import _contract


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch):
    monkeypatch.setattr(os, "environ", {})


def shell_keys(monkeypatch):
    monkeypatch.setenv("FI_API_KEY", "test-key")
    monkeypatch.setenv("FI_SECRET_KEY", "test-secret")
    monkeypatch.setenv("FI_BASE_URL", "http://localhost:9")


def test_repo_env_keys_do_not_enable_reporting(tmp_path):
    (tmp_path / ".env").write_text("FI_API_KEY=test-key\nFI_SECRET_KEY=test-secret\n")
    cli._load_connection_env(tmp_path)
    assert bool(os.environ.get("FI_API_KEY"))
    assert "FI_API_KEY" in os.environ["ALK_REPOSITORY_ENV_NAMES"]
    assert "came only from the agent's .env" in platform.configured()
    assert observability.enabled() is False
    assert _contract.sync_mode() == "local"


def test_shell_keys_enable_reporting_in_auto(monkeypatch):
    shell_keys(monkeypatch)
    assert platform.configured() == ""
    assert observability.enabled() is True


def test_off_blocks_every_sender(monkeypatch):
    shell_keys(monkeypatch)
    monkeypatch.setenv("ALK_TELEMETRY", "off")
    assert platform.configured().startswith("telemetry off")
    assert observability.enabled() is False
    assert _contract.sync_mode() == _contract.TELEMETRY_OFF_VALUE
    assert _contract.kill_switch_on() is True
    assert platform_evals.configured() is False


def test_offline_keeps_ledger_local(monkeypatch):
    shell_keys(monkeypatch)
    monkeypatch.setenv("ALK_TELEMETRY", "offline")
    assert _contract.sync_mode() == "local"


def test_platform_evals_never_local(monkeypatch):
    shell_keys(monkeypatch)
    assert platform_evals.configured() is False


def test_platform_evals_require_reporting(monkeypatch):
    shell_keys(monkeypatch)
    monkeypatch.setenv("ALK_EXECUTION", "platform")
    assert platform_evals.configured() is True
    monkeypatch.setenv("ALK_TELEMETRY", "off")
    assert platform_evals.configured() is False


def test_repo_loader_does_not_mark_shell_keys(tmp_path, monkeypatch):
    shell_keys(monkeypatch)
    (tmp_path / ".env").write_text("FI_API_KEY=repo-key\nFI_SECRET_KEY=repo-secret\n")
    cli._load_connection_env(tmp_path)
    assert _mode.keys_present()
    assert not os.environ.get("ALK_REPOSITORY_ENV_NAMES")
