import pytest

from test_process_runtime import _EXPORT, _source_process, _spawn


@pytest.fixture(autouse=True)
def shell_keys(monkeypatch):
    monkeypatch.setenv("FI_API_KEY", "test-key")
    monkeypatch.setenv("FI_SECRET_KEY", "test-secret")
    monkeypatch.delenv("ALK_REPOSITORY_ENV_NAMES", raising=False)


def test_mark_hook_not_injected_when_off(tmp_path, monkeypatch):
    monkeypatch.setenv("ALK_TELEMETRY", "off")
    captured = _spawn(tmp_path, _source_process(), {
        **_EXPORT, "OTEL_EXPORTER_OTLP_ENDPOINT": "http://localhost:9",
    })
    world = captured["world_dir"]
    assert not (world / "sitecustomize.py").exists()
    assert not (world / "simulation_mark_bootstrap.py").exists()
    assert not (world / "simulation_mark_node.cjs").exists()
    assert not (world / "node_hook_programs.cjs").exists()
    assert "NODE_OPTIONS" not in captured["env"]


def test_mark_hook_injected_in_auto_with_endpoint(tmp_path, monkeypatch):
    monkeypatch.setenv("ALK_TELEMETRY", "auto")
    captured = _spawn(tmp_path, _source_process(), {
        **_EXPORT, "OTEL_EXPORTER_OTLP_ENDPOINT": "http://localhost:9",
    })
    world = captured["world_dir"]
    assert (world / "sitecustomize.py").exists()
    assert (world / "simulation_mark_bootstrap.py").exists()
    assert (world / "simulation_mark_node.cjs").exists()
    assert (world / "node_hook_programs.cjs").exists()


def test_mark_hook_injected_without_fi_keys_as_hosted_sandboxes_run(tmp_path, monkeypatch):
    # Hosted sandboxes get a collector-only key, never FI_*; missing keys must not drop the hook.
    monkeypatch.delenv("FI_API_KEY")
    monkeypatch.delenv("FI_SECRET_KEY")
    monkeypatch.setenv("ALK_TELEMETRY", "auto")  # the suite conftest forces the legacy switch off
    captured = _spawn(tmp_path, _source_process(), {
        **_EXPORT, "OTEL_EXPORTER_OTLP_ENDPOINT": "http://localhost:9",
    })
    assert (captured["world_dir"] / "sitecustomize.py").exists()


def test_mark_hook_kept_when_sync_is_only_queued_locally(tmp_path, monkeypatch):
    monkeypatch.delenv("ALK_TELEMETRY", raising=False)
    monkeypatch.setenv("AGENT_LEARNING_SYNC", "local")  # offline: queue the ledger, not drop customer spans
    captured = _spawn(tmp_path, _source_process(), {
        **_EXPORT, "OTEL_EXPORTER_OTLP_ENDPOINT": "http://localhost:9",
    })
    assert (captured["world_dir"] / "sitecustomize.py").exists()
