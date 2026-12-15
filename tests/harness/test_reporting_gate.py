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


def test_repo_env_keys_do_not_enable_reporting(tmp_path, monkeypatch):
    monkeypatch.setenv("ALK_TELEMETRY", "auto")  # even opted in
    (tmp_path / ".env").write_text("FI_API_KEY=test-key\nFI_SECRET_KEY=test-secret\n")
    cli._load_connection_env(tmp_path)
    assert bool(os.environ.get("FI_API_KEY"))
    assert "FI_API_KEY" in os.environ["ALK_REPOSITORY_ENV_NAMES"]
    assert "came only from the agent's .env" in platform.configured()
    assert observability.enabled() is False
    assert _contract.sync_mode() == "auto"  # but _run's keys_present check keeps it local


def test_keyed_default_sends_nothing(monkeypatch):
    # Opt-in: keys in the shell are not consent to send runs.
    shell_keys(monkeypatch)
    assert "opt-in" in platform.configured()
    assert observability.enabled() is False
    assert _contract.sync_mode() == "local"
    assert _contract.kill_switch_on() is False
    assert platform_evals.configured() is False


def test_platform_execution_is_the_opt_in(monkeypatch):
    shell_keys(monkeypatch)
    monkeypatch.setenv("ALK_EXECUTION", "platform")
    assert _mode.current().telemetry is _mode.Telemetry.AUTO
    assert platform_evals.configured() is True


def test_shell_keys_enable_reporting_in_auto(monkeypatch):
    shell_keys(monkeypatch)
    monkeypatch.setenv("ALK_TELEMETRY", "auto")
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
    monkeypatch.setenv("ALK_TELEMETRY", "auto")
    assert platform_evals.configured() is False


def test_platform_evals_require_reporting(monkeypatch):
    shell_keys(monkeypatch)
    monkeypatch.setenv("ALK_TELEMETRY", "auto")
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


@pytest.mark.parametrize("name", [
    "FI_BASE_URL", "HARNESS_PLATFORM_URL", "HARNESS_OBSERVABILITY_URL",
    "FUTURE_AGI_API_URL", "AGENT_LEARNING_API_URL", "FI_TRACES_URL",
    "OTEL_EXPORTER_OTLP_ENDPOINT", "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
    "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT", "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT",
])
@pytest.mark.parametrize("shell_set", [False, True])
def test_repo_cannot_set_reporting_destinations(tmp_path, monkeypatch, name, shell_set):
    monkeypatch.setenv("FI_API_KEY", "test-key")
    monkeypatch.setenv("FI_SECRET_KEY", "test-secret")
    monkeypatch.setenv("ALK_TELEMETRY", "auto")
    if shell_set:
        monkeypatch.setenv(name, "https://shell.example")
    (tmp_path / ".env").write_text(f"{name}=https://repository.example\n")
    loaded = cli._load_connection_env(tmp_path)
    assert name not in loaded
    assert os.environ.get(name) == ("https://shell.example" if shell_set else None)
    assert _mode.keys_present()


def test_sync_mode_is_auto_only_when_opted_in(monkeypatch):
    assert _contract.sync_mode() == "local"
    monkeypatch.setenv("ALK_TELEMETRY", "auto")
    assert _contract.sync_mode() == "auto"


@pytest.mark.parametrize("legacy,expected", [("off", True), ("0", True), ("on", False), ("", False)])
def test_invalid_mode_kill_switch_falls_back(monkeypatch, legacy, expected):
    monkeypatch.setenv("ALK_TELEMETRY", "invalid")
    monkeypatch.setenv("AGENT_LEARNING_TELEMETRY", legacy)
    assert _contract.kill_switch_on() is expected


@pytest.mark.parametrize("opt_in", [{"ALK_TELEMETRY": "on"}, {"ALK_TELEMETRY": "auto"}, {"AGENT_LEARNING_SYNC": "auto"}])
def test_a_set_kill_switch_beats_every_opt_in(monkeypatch, opt_in):
    shell_keys(monkeypatch)
    for name, value in opt_in.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("AGENT_LEARNING_TELEMETRY", "off")
    assert _contract.kill_switch_on() is True
    assert _contract.sync_mode() == "off"
    assert _mode.reporting_blocked()


def _finalize_calls(tmp_path, monkeypatch):
    from fi.alk.telemetry import _emit
    from fi.alk.telemetry._run import run_telemetry

    monkeypatch.setenv("ALK_TELEMETRY", "auto")  # the suite conftest queues sync locally
    monkeypatch.setenv("AGENT_LEARNING_LEDGER_PATH", str(tmp_path / "ledger"))
    calls = []
    monkeypatch.setattr(_emit, "keyed_emit", lambda **kw: calls.append(kw) or {"status": "local", "trace_id": None})
    with run_telemetry(kind="simulate", name="gate"):
        pass
    return calls


def test_repo_keys_never_reach_the_run_exporter(tmp_path, monkeypatch):
    monkeypatch.delenv("FI_API_KEY", raising=False)
    monkeypatch.delenv("FI_SECRET_KEY", raising=False)
    source = tmp_path / "agent"
    source.mkdir()
    (source / ".env").write_text("FI_API_KEY=test-key\nFI_SECRET_KEY=test-secret\n")
    cli._load_connection_env(source)
    assert _finalize_calls(tmp_path, monkeypatch) == []


def test_shell_keys_reach_the_run_exporter(tmp_path, monkeypatch):
    monkeypatch.setenv("FI_API_KEY", "shell-key")
    monkeypatch.setenv("FI_SECRET_KEY", "shell-secret")
    monkeypatch.delenv("ALK_REPOSITORY_ENV_NAMES", raising=False)
    assert len(_finalize_calls(tmp_path, monkeypatch)) == 1


def test_a_hosted_worker_is_platform_execution(monkeypatch):
    # The sandbox server sets only ALK_HOSTED_EXECUTION for its workers, never ALK_EXECUTION.
    # Hosted workers authenticate platform evals via HARNESS_PLATFORM_*, never customer FI_*.
    shell_keys(monkeypatch)
    monkeypatch.setenv("ALK_HOSTED_EXECUTION", "1")
    assert _mode.current().execution is _mode.Execution.PLATFORM
    assert platform_evals.configured() is False

    monkeypatch.setenv("HARNESS_PLATFORM_API_KEY", "platform-key")
    monkeypatch.setenv("HARNESS_PLATFORM_SECRET_KEY", "platform-secret")
    assert platform_evals.configured() is True
    monkeypatch.setenv("ALK_HOSTED_EXECUTION", "0")
    assert platform_evals.configured() is False


def test_a_hosted_worker_keeps_an_explicit_kill_switch(monkeypatch):
    monkeypatch.setenv("HARNESS_PLATFORM_API_KEY", "platform-key")
    monkeypatch.setenv("HARNESS_PLATFORM_SECRET_KEY", "platform-secret")
    monkeypatch.setenv("ALK_HOSTED_EXECUTION", "1")
    monkeypatch.setenv("AGENT_LEARNING_TELEMETRY", "off")
    assert platform_evals.configured() is False
