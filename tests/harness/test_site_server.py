"""Simulated website server (`fi.alk.harness.site_server`): static pages, `/api/<tool>`, key auth, headers."""

from __future__ import annotations

import os
import uuid
from pathlib import Path
from typing import Any

import pytest
import httpx
from starlette.testclient import TestClient

from fi.alk.environments import designed
from fi.alk.harness import call_runner as cr
from fi.alk.harness.bindings import BoundResult
from fi.alk.harness.releases import TOOLS, WORLD, load_tools, world_seed_sql, PolicyProfile
from fi.alk.harness.site_server import (
    SITE_DIRECT_ACCESS,
    SITE_KEY_HEADER,
    _resolve_static_file,
    build_app,
)
from fi.alk.harness.world_tools import WorldTools, load_handlers

TASKLY_SOURCE = Path(__file__).resolve().parents[2] / "src" / "fi" / "alk" / "environments" / "taskly_site"


class _FakeWorld:
    def __init__(self) -> None:
        self.database_url = "postgresql://unused/world"
        self.calls: list[tuple[str, Any]] = []
        self.closed = False

    def call(self, tool: str, arguments: Any) -> BoundResult:
        self.calls.append((tool, arguments))
        if tool == "taskly_list_todos":
            return BoundResult("ok", "[]", {"todos": [{"id": "t-001"}], "total": 1}, "")
        if tool == "taskly_add_todo":
            return BoundResult("ok", "added", {"todo": {"id": "t-121", **arguments}}, "")
        if tool == "taskly_delete_todo":
            return BoundResult("refused", "", None, "Completed todo cannot be deleted.")
        return BoundResult("invalid", "", None, f"no such tool {tool!r}")

    def close(self) -> None:
        self.closed = True


def _site_dir(tmp_path: Path) -> Path:
    site = tmp_path / "site"
    site.mkdir()
    (site / "index.html").write_text("<!doctype html><html><body>Taskly</body></html>", encoding="utf-8")
    (site / "styles.css").write_text("body { margin: 0; }", encoding="utf-8")
    (site / "app.js").write_text("console.log('taskly');", encoding="utf-8")
    return site


def _assert_security_headers(response) -> None:
    assert response.headers["content-security-policy"] == "default-src 'self'"
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-content-type-options"] == "nosniff"


def test_healthz_answers_without_site_key_and_carries_security_headers(tmp_path: Path) -> None:
    world = _FakeWorld()
    denied: list[tuple[str, str, str]] = []
    app = build_app(
        world,  # type: ignore[arg-type]
        site_dir=_site_dir(tmp_path),
        site_key="secret-lease-key",
        on_direct_access=lambda name, method, path: denied.append((name, method, path)),
    )
    with TestClient(app) as client:
        resp = client.get("/healthz")
    assert resp.status_code == 200
    assert resp.json() == {"ok": True}
    _assert_security_headers(resp)
    assert denied == []
    assert world.closed is True


def test_missing_or_wrong_site_key_returns_403_and_records_direct_access(tmp_path: Path) -> None:
    world = _FakeWorld()
    denied: list[tuple[str, str, str]] = []
    app = build_app(
        world,  # type: ignore[arg-type]
        site_dir=_site_dir(tmp_path),
        site_key="secret-lease-key",
        on_direct_access=lambda name, method, path: denied.append((name, method, path)),
    )
    with TestClient(app) as client:
        r_page = client.get("/")
        r_api_missing = client.post("/api/taskly_add_todo", json={"title": "Bypass", "list": "Work"})
        r_api_wrong = client.post(
            "/api/taskly_add_todo",
            headers={SITE_KEY_HEADER: "wrong-key"},
            json={"title": "Bypass", "list": "Work"},
        )
        r_api_non_ascii = client.post(
            "/api/taskly_add_todo",
            headers=httpx.Headers([(SITE_KEY_HEADER.encode("ascii"), b"bad-\xe9\xff-key")]),
            json={"title": "Bypass", "list": "Work"},
        )

    for resp in (r_page, r_api_missing, r_api_wrong, r_api_non_ascii):
        assert resp.status_code == 403
        assert resp.json()["ok"] is False
        _assert_security_headers(resp)
    assert world.calls == []
    assert denied == [
        (SITE_DIRECT_ACCESS, "GET", "/"),
        ("taskly_add_todo", "POST", "/api/taskly_add_todo"),
        ("taskly_add_todo", "POST", "/api/taskly_add_todo"),
        ("taskly_add_todo", "POST", "/api/taskly_add_todo"),
    ]


def test_static_files_spa_fallback_and_path_traversal_refusal(tmp_path: Path) -> None:
    world = _FakeWorld()
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    site = _site_dir(tmp_path)
    (site / "sub").mkdir()
    escape_link = site / "escape.txt"
    escape_link.symlink_to(outside)

    # Direct resolver checks: parent traversal and symlinks escaping site_root return None.
    site_root = site.resolve()
    assert _resolve_static_file(site_root, "../outside.txt") is None
    assert _resolve_static_file(site_root, "/../outside.txt") is None
    assert _resolve_static_file(site_root, "/sub/../../outside.txt") is None
    assert _resolve_static_file(site_root, "/escape.txt") is None

    app = build_app(
        world,  # type: ignore[arg-type]
        site_dir=site,
        site_key="k",
        on_direct_access=lambda *_: None,
    )
    headers = {SITE_KEY_HEADER: "k"}
    with TestClient(app) as client:
        r_index = client.get("/", headers=headers)
        r_route = client.get("/lists/new", headers=headers)
        r_css = client.get("/styles.css", headers=headers)
        r_js = client.get("/app.js", headers=headers)
        r_missing_asset = client.get("/missing.js", headers=headers)
        r_encoded_escape = client.get("/%2e%2e/outside.txt", headers=headers)
        r_slash_escape = client.get("/..%2Foutside.txt", headers=headers)
        r_nested_escape = client.get("/sub/%2e%2e/%2e%2e/outside.txt", headers=headers)
        r_symlink_escape = client.get("/escape.txt", headers=headers)
        r_api_get = client.get("/api/taskly_list_todos", headers=headers)

    assert r_index.status_code == 200 and "Taskly" in r_index.text
    assert r_route.status_code == 200 and "Taskly" in r_route.text
    assert r_css.status_code == 200 and "text/css" in r_css.headers["content-type"]
    assert r_js.status_code == 200 and "javascript" in r_js.headers["content-type"]
    assert r_missing_asset.status_code == 404
    for resp in (r_encoded_escape, r_slash_escape, r_nested_escape, r_symlink_escape):
        assert resp.status_code == 404
        assert "secret" not in resp.text
    assert r_api_get.status_code == 405
    for resp in (
        r_index,
        r_route,
        r_css,
        r_js,
        r_missing_asset,
        r_encoded_escape,
        r_slash_escape,
        r_nested_escape,
        r_symlink_escape,
        r_api_get,
    ):
        _assert_security_headers(resp)


def test_api_tool_routes_reads_writes_refusals_and_bad_json(tmp_path: Path) -> None:
    world = _FakeWorld()
    app = build_app(
        world,  # type: ignore[arg-type]
        site_dir=_site_dir(tmp_path),
        site_key="k",
        on_direct_access=lambda *_: None,
    )
    headers = {SITE_KEY_HEADER: "k"}
    with TestClient(app) as client:
        r_read = client.post("/api/taskly_list_todos", headers=headers, json={})
        r_write = client.post(
            "/api/taskly_add_todo", headers=headers, json={"title": "Review release notes", "list": "Work"}
        )
        r_refuse = client.post(
            "/api/taskly_delete_todo", headers=headers, json={"todo_id": "t-003"}
        )
        r_unknown = client.post("/api/nonexistent", headers=headers, json={})
        r_bad_json = client.post(
            "/api/taskly_list_todos", headers=headers, content=b"{not-json"
        )
        r_list_body = client.post("/api/taskly_list_todos", headers=headers, json=[1, 2])

    assert r_read.status_code == 200 and r_read.json() == {
        "ok": True,
        "result": {"todos": [{"id": "t-001"}], "total": 1},
    }
    assert r_write.status_code == 200 and r_write.json()["ok"] is True
    assert r_refuse.status_code == 422 and r_refuse.json() == {
        "ok": False,
        "error": "Completed todo cannot be deleted.",
    }
    assert r_unknown.status_code == 400 and r_unknown.json()["ok"] is False
    assert r_bad_json.status_code == 400 and r_bad_json.json()["ok"] is False
    assert r_list_body.status_code == 400 and r_list_body.json()["ok"] is False
    for resp in (r_read, r_write, r_refuse, r_unknown, r_bad_json, r_list_body):
        _assert_security_headers(resp)


@pytest.fixture
def taskly_pg_dsn(tmp_path: Path):
    admin = os.environ.get("ALK_TEST_POSTGRES_DSN") or os.environ.get("ALK_RELEASE_POSTGRES_DSN")
    if not admin:
        pytest.skip("needs ALK_TEST_POSTGRES_DSN or ALK_RELEASE_POSTGRES_DSN")
    import psycopg
    from psycopg.conninfo import make_conninfo

    env_dir = tmp_path / "env"
    designed.build_environment(TASKLY_SOURCE, env_dir)
    dbname = f"alk_site_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute(f'CREATE DATABASE "{dbname}"')
    try:
        dsn = make_conninfo(admin, dbname=dbname)
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute(world_seed_sql(env_dir, PolicyProfile()))
        yield env_dir, dsn
    finally:
        with psycopg.connect(admin, autocommit=True) as conn:
            conn.execute(f'DROP DATABASE IF EXISTS "{dbname}" WITH (FORCE)')


def test_site_server_against_postgres_traces_reads_writes_refusals_and_direct_access(
    taskly_pg_dsn: tuple[Path, str],
) -> None:
    env_dir, dsn = taskly_pg_dsn
    world = WorldTools(
        load_handlers(env_dir / TOOLS, env_dir / WORLD / "handlers"),
        load_tools(env_dir),
        dsn,
        binding=None,
    )
    app = build_app(world, site_dir=env_dir / "site", site_key="pg-site-key")
    headers = {SITE_KEY_HEADER: "pg-site-key"}

    with TestClient(app) as client:
        # 1. Read-only page load leaves no_change=True and effect='read'.
        r_list = client.post("/api/taskly_list_todos", headers=headers, json={"list": "Work"})
        assert r_list.status_code == 200
        assert r_list.json()["result"]["total"] == 30

        log_after_read = cr._read_action_log(dsn)
        assert [row["effect"] for row in log_after_read] == ["read"]
        changes_after_read = cr.trial_state_changes(log_after_read, {})[0]
        assert changes_after_read["read"] == 1
        assert changes_after_read["read_actions"] == ["taskly_list_todos"]
        assert changes_after_read["committed"] == 0
        assert changes_after_read["no_change"] is True

        # 2. Write commits with effect='write'.
        r_add = client.post(
            "/api/taskly_add_todo",
            headers=headers,
            json={"title": "Verify reset proof", "list": "Work", "priority": "high"},
        )
        assert r_add.status_code == 200
        assert r_add.json()["result"]["todo"]["id"] == "t-121"

        # 3. World rule refusal on completed todo t-003.
        r_refused = client.post(
            "/api/taskly_delete_todo",
            headers=headers,
            json={"todo_id": "t-003"},
        )
        assert r_refused.status_code == 422

        # 4. Direct access without site key -> 403 + site_direct_access refused trace row.
        r_direct = client.post(
            "/api/taskly_add_todo",
            json={"title": "Unauthorized bypass", "list": "Work"},
        )
        assert r_direct.status_code == 403

    full_log = cr._read_action_log(dsn)
    agent = cr.trial_state_changes(full_log, {})[0]
    assert agent["read"] == 1
    assert agent["committed"] == 1
    assert agent["committed_actions"] == ["taskly_add_todo"]
    assert agent["refused"] == 2
    assert agent["no_change"] is False
    refusal_codes = [item["code"] for item in agent["refused_actions"]]
    assert refusal_codes == ["world_rule", SITE_DIRECT_ACCESS]
