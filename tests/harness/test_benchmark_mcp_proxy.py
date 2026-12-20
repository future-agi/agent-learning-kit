"""Unit tests for benchmark_mcp_proxy path allowlist enforcement."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from fi.alk.harness.benchmark_mcp_proxy import _allowed_forward_path, make_handler


@pytest.mark.parametrize(
    "method, path, expected",
    [
        ("POST", "/mcp", "/mcp"),
        ("GET", "/mcp", "/mcp"),
        ("DELETE", "/mcp", "/mcp"),
        ("GET", "/tools", "/tools"),
        ("POST", "/tools/lookup_order", "/tools/lookup_order"),
        ("POST", "/tools/aliased_tool", "/tools/real_world_tool"),
    ],
)
def test_allowed_forward_path_accepts_declared_routes(method, path, expected):
    assert (
        _allowed_forward_path(method, path, {"aliased_tool": "real_world_tool"})
        == expected
    )


@pytest.mark.parametrize(
    "method, path",
    [
        ("POST", "/reset"),
        ("POST", "/evaluate"),
        ("GET", "/state"),
        ("GET", "/admin/secrets"),
        ("POST", "/tools/../reset"),
        ("POST", "/tools/%2e%2e/reset"),
        ("POST", "/tools/a/b"),
        ("POST", "/tools/"),
        ("GET", "/tools/lookup_order"),
        ("POST", "/mcp?extra=1"),
    ],
)
def test_allowed_forward_path_rejects_undeclared_or_traversal_routes(method, path):
    assert _allowed_forward_path(method, path, {}) is None


def test_proxy_refuses_disallowed_paths_without_contacting_upstream(tmp_path):
    upstream_hits: list[tuple[str, str]] = []

    class _UpstreamHandler(BaseHTTPRequestHandler):
        def _record(self):
            upstream_hits.append((self.command, self.path))
            body = json.dumps({"ok": True, "path": self.path}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_GET = _record
        do_POST = _record
        do_DELETE = _record

        def log_message(self, format, *args):  # noqa: A002
            pass

    upstream = ThreadingHTTPServer(("127.0.0.1", 0), _UpstreamHandler)
    target_file = tmp_path / "target.txt"
    target_file.write_text(
        f"http://127.0.0.1:{upstream.server_address[1]}", encoding="utf-8"
    )
    proxy = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(target_file, {}))
    t_up = threading.Thread(target=upstream.serve_forever, daemon=True)
    t_px = threading.Thread(target=proxy.serve_forever, daemon=True)
    t_up.start()
    t_px.start()
    base = f"http://127.0.0.1:{proxy.server_address[1]}"
    try:
        req = urllib.request.Request(f"{base}/reset", data=b"{}", method="POST")
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(req, timeout=5)
        assert exc_info.value.code == 403
        assert upstream_hits == []

        ok_req = urllib.request.Request(
            f"{base}/tools/get_user", data=b"{}", method="POST"
        )
        with urllib.request.urlopen(ok_req, timeout=5) as resp:
            assert resp.status == 200
            assert json.loads(resp.read().decode("utf-8"))["path"] == "/tools/get_user"
        assert upstream_hits == [("POST", "/tools/get_user")]
    finally:
        proxy.shutdown()
        proxy.server_close()
        upstream.shutdown()
        upstream.server_close()
