"""Tests for sandbox_server HTTP middleware and response headers."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from fi.alk.harness import sandbox_server


def test_isolation_unavailable_503_carries_x_ors_server_header(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("ALK_SANDBOX_TOKEN", "test-token")
    monkeypatch.setattr(sandbox_server, "isolation_state", lambda: "unavailable")
    client = TestClient(sandbox_server.create_app(root=tmp_path, serve_rl=True))

    resp = client.get("/list_environments", headers={"Authorization": "Bearer test-token"})
    assert resp.status_code == 503
    assert resp.json()["detail"]["error"] == "isolation_unavailable"
    assert resp.headers.get("X-ORS-Server") == "alk"

    health = client.get("/health")
    assert health.status_code == 200
    assert health.headers.get("X-ORS-Server") == "alk"
