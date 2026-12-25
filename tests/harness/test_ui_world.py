"""The local World tab previews an SQLite session through its HTTP endpoint."""

import sqlite3
from contextlib import closing
from importlib import import_module
from pathlib import Path

from fastapi.testclient import TestClient

from fi.alk.harness import sessions


def test_world_preview_lists_user_tables_and_renders_blob_sizes(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2]))
    monkeypatch.setattr(sessions, "SESSIONS", tmp_path)
    server = import_module("harness-ui.server")
    monkeypatch.setattr(server, "current", sessions.Session(id="preview", path=tmp_path))

    with closing(sqlite3.connect(tmp_path / "world.sqlite")) as db:
        db.executescript(
            'CREATE TABLE files (id INTEGER PRIMARY KEY AUTOINCREMENT, image BLOB);'
            "INSERT INTO files (image) VALUES (x'ffd8ff');"
            "CREATE TABLE sqlitesales (total INTEGER);"
            "INSERT INTO sqlitesales VALUES (42);"
            'CREATE TABLE "daily ""sales""" (total INTEGER);'
        )

    response = TestClient(server.app).get("/api/world")
    assert response.status_code == 200
    tables = {table["name"]: table for table in response.json()["tables"]}
    assert set(tables) == {"files", "sqlitesales", 'daily "sales"'}
    assert tables["files"]["rows"] == [{"id": 1, "image": "<blob 3 bytes>"}]
    assert tables["sqlitesales"]["rows"] == [{"total": 42}]
    assert tables['daily "sales"']["count"] == 0
