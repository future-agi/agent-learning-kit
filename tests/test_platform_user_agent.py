"""Verify ALK sends User-Agent: agent-learning-kit/<ver> on platform HTTP calls."""

from __future__ import annotations

import inspect
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import fi.alk as alk
from fi.alk._user_agent import alk_user_agent, with_alk_user_agent
from fi.alk.config import AgentLearningConfig
from fi.alk.harness.platform import Platform
from fi.alk.studio import _download, _generate
from fi.alk.telemetry import _emit, _run, _sync, _url, build_ledger_row
from fi.alk.telemetry._ledger import RunLedger
from fi.opt.observability import _FutureAGISDKDatasetPublisher
from fi.simulate.results.futureagi import _open_client


class _RecorderServer:
    """Loopback HTTP server recording incoming User-Agent headers."""

    def __init__(self, body: dict[str, Any] | None = None) -> None:
        self.user_agents: list[str | None] = []
        payload = json.dumps(body or {"result": {"ok": True}}).encode("utf-8")
        recorded = self.user_agents

        class _Handler(BaseHTTPRequestHandler):
            def _reply(self) -> None:
                length = int(self.headers.get("Content-Length", "0") or "0")
                if length:
                    self.rfile.read(length)
                recorded.append(self.headers.get("User-Agent"))
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            do_GET = _reply
            do_POST = _reply

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

        self._server = HTTPServer(("127.0.0.1", 0), _Handler)
        self.base_url = f"http://127.0.0.1:{self._server.server_port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> _RecorderServer:
        self._thread.start()
        return self

    def __exit__(self, *args: Any) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


def test_with_alk_user_agent_adds_token_and_honors_caller_header() -> None:
    expected = f"agent-learning-kit/{alk.__version__}"
    assert alk_user_agent() == expected

    stamped = with_alk_user_agent({"X-Api-Key": "k"})
    assert stamped == {"X-Api-Key": "k", "User-Agent": expected}

    kept_exact = with_alk_user_agent({"X-Api-Key": "k", "User-Agent": "custom/1.0"})
    assert kept_exact == {"X-Api-Key": "k", "User-Agent": "custom/1.0"}

    kept_lower = with_alk_user_agent({"X-Api-Key": "k", "user-agent": "custom-lower/2.0"})
    assert kept_lower == {"X-Api-Key": "k", "user-agent": "custom-lower/2.0"}


def test_harness_platform_calls_and_recording_upload_send_alk_user_agent(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    expected = alk_user_agent()
    audio = tmp_path / "call.wav"
    audio.write_bytes(b"RIFF\x00\x00\x00\x00WAVE")

    with _RecorderServer() as server:
        client = Platform(base=server.base_url, key="k", secret="s")
        assert client._headers()["User-Agent"] == expected
        client._call("/run-tests/ping/", {"ok": True})
        client.recording("call-123", audio)

        assert server.user_agents == [expected, expected]


def test_telemetry_url_resolve_sends_alk_user_agent(monkeypatch) -> None:
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    expected = alk_user_agent()
    with _RecorderServer(body={"results": [{"name": "agent-learning", "id": "proj-1"}]}) as server:
        cfg = AgentLearningConfig(api_key="k", secret_key="s", api_url=server.base_url)
        project_id = _url._resolve_project_id("agent-learning", cfg)

        assert project_id == "proj-1"
        assert server.user_agents == [expected]


def test_telemetry_run_and_sync_pass_alk_user_agent_header(monkeypatch, tmp_path: Path) -> None:
    expected = alk_user_agent()
    captured: list[dict[str, str]] = []

    def fake_keyed_emit(**kwargs: Any) -> dict[str, Any]:
        captured.append(dict(kwargs["headers"]))
        return {"status": "synced", "trace_id": "a" * 32, "reason": "ok"}

    monkeypatch.setenv("AGENT_LEARNING_LEDGER_PATH", str(tmp_path))
    monkeypatch.setenv("AGENT_LEARNING_SYNC", "auto")
    monkeypatch.delenv("AGENT_LEARNING_TELEMETRY", raising=False)
    monkeypatch.setenv("FI_API_KEY", "k")
    monkeypatch.setenv("FI_SECRET_KEY", "s")
    monkeypatch.setattr(_emit, "keyed_emit", fake_keyed_emit)
    monkeypatch.setattr(
        _url,
        "build_dashboard_url",
        lambda proj, tid, config=None: {"url": "https://app.example/t", "kind": "deep_link"},
    )
    monkeypatch.setattr(_sync, "_collector_reachable", lambda base, timeout=3.0: (True, "ok"))

    rec = _run.RunRecorder(kind="bench", name="ua-check")
    summary = _run._finalize(rec, project_name=None)
    assert summary.status == "synced"

    row = build_ledger_row({"phase": "bench", "name": "ua-check"})
    ledger = RunLedger(tmp_path)
    result = _sync.sync_run(row, ledger=ledger)
    assert result["status"] == "synced"

    assert len(captured) == 2
    assert captured[0]["User-Agent"] == expected
    assert captured[1]["User-Agent"] == expected


def test_studio_download_sends_alk_user_agent_and_honors_override(monkeypatch) -> None:
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    expected = alk_user_agent()
    cfg = AgentLearningConfig(api_key="k", secret_key="s")
    assert _download._headers(cfg)["User-Agent"] == expected

    with _RecorderServer(body={"results": []}) as server:
        _download._get_json(f"{server.base_url}/items/", {"X-Api-Key": "k"})
        _download._get_json(
            f"{server.base_url}/items/",
            {"X-Api-Key": "k", "User-Agent": "caller-override/1.0"},
        )
        _generate._request_json(f"{server.base_url}/generate/", {"X-Api-Key": "k"})
        assert server.user_agents == [expected, "caller-override/1.0", expected]


def test_simulate_results_futureagi_client_sends_alk_user_agent(monkeypatch) -> None:
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    expected = alk_user_agent()
    with _RecorderServer(body={"result": {"ok": True}}) as server:
        with _open_client(server.base_url, "k", "s") as client:
            resp = client.post("/simulate/api/alk-simulate/ping/", json={"ok": True})
            assert resp.status_code == 200
        assert server.user_agents == [expected]


def test_opt_dataset_publisher_overrides_user_agent_to_alk() -> None:
    expected = alk_user_agent()
    captured_kwargs: dict[str, Any] = {}

    class _FakeDataset:
        def __init__(self, **kwargs: Any) -> None:
            captured_kwargs.update(kwargs)

        def get_config(self) -> Any:
            return type("Cfg", (), {"id": "ds-1", "name": "reg"})()

        def add_rows(self, rows: Any) -> _FakeDataset:
            return self

    class _FakeModelTypes:
        GENERATIVE_LLM = "generative_llm"

    publisher = object.__new__(_FutureAGISDKDatasetPublisher)
    publisher.Dataset = _FakeDataset
    publisher.DatasetConfig = lambda **kw: kw
    publisher.ModelTypes = _FakeModelTypes
    publisher.fi_api_key = "k"
    publisher.fi_secret_key = "s"
    publisher.fi_base_url = "https://api.example"
    publisher.timeout = 10

    publisher.publish_regression_dataset(
        dataset_name="reg",
        dataset_id="ds-1",
        columns=[],
        rows=[],
        metadata={},
    )
    assert captured_kwargs["user_agent"] == expected


def test_public_alk_api_unchanged() -> None:
    assert list(inspect.signature(Platform.__init__).parameters) == ["self", "base", "key", "secret"]
    assert "_user_agent" not in alk.__all__
    assert "alk_user_agent" not in alk.__all__
