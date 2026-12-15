"""Real-Chromium tests for ``BrowserSession.arm_determinism`` across sessions, resets, and CDP anti-tamper lock."""

from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from fi.alk.harness.browser_door import BrowserSession, chromium_available
from fi.alk.harness.browser_environment import DeterminismConfig

HAS_CHROMIUM = chromium_available()

_TEST_EPOCH_MS = 1765238400000
_TEST_SEED = 1337
_TEST_TIMEZONE = "America/New_York"
_TEST_LOCALE = "fr-FR"


def _start_determinism_fixture_server() -> tuple[ThreadingHTTPServer, str]:
    """Simple local HTTP page that reads Date, Intl timezone/locale, Math.random, and crypto.randomUUID on load."""
    html = (
        "<!doctype html><html><head><title>Determinism Fixture</title></head>"
        "<body>"
        "<h1 id='title'>Determinism Ready</h1>"
        "<script>"
        "window.__detSample = {"
        "  now: Date.now(),"
        "  iso: new Date().toISOString(),"
        "  tz: Intl.DateTimeFormat().resolvedOptions().timeZone,"
        "  locale: Intl.DateTimeFormat().resolvedOptions().locale,"
        "  rand: [Math.random(), Math.random(), Math.random()],"
        "  uuids: [crypto.randomUUID(), crypto.randomUUID()]"
        "};"
        "</script>"
        "</body></html>"
    ).encode("utf-8")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args: Any) -> None:
            return

        def do_GET(self) -> None:  # noqa: N802
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    return server, f"http://127.0.0.1:{port}/"


@pytest.mark.skipif(not HAS_CHROMIUM, reason="alk-chromium not available")
def test_arm_determinism_matches_across_independent_sessions_and_resets(
    tmp_path: Path,
) -> None:
    """Two independent alk-chromium sessions and a reset() produce identical Date.now, timezone, Math.random, and randomUUID."""
    server, url = _start_determinism_fixture_server()
    cfg = DeterminismConfig(
        capture_epoch_ms=_TEST_EPOCH_MS,
        seed=_TEST_SEED,
        timezone=_TEST_TIMEZONE,
        locale=_TEST_LOCALE,
        freeze_clock=True,
    )
    s1 = BrowserSession(tmp_path / "det-s1")
    s2 = BrowserSession(tmp_path / "det-s2")
    try:
        s1.start()
        s1.arm_determinism(cfg)
        s1.navigate(url, wait_seconds=0.3)
        sample_1 = s1.evaluate("window.__detSample", internal=True)

        assert sample_1["now"] == _TEST_EPOCH_MS
        assert sample_1["tz"] == _TEST_TIMEZONE
        assert str(sample_1["locale"]).lower().startswith("fr")
        assert len(sample_1["rand"]) == 3
        assert len(sample_1["uuids"]) == 2
        assert sample_1["uuids"][0] != sample_1["uuids"][1]

        # Agent attempts to tamper with timezone/locale/virtual-time are refused with determinism_locked.
        refused_tz = s1.proxy._check_and_observe_command(
            {
                "id": 10,
                "method": "Emulation.setTimezoneOverride",
                "params": {"timezoneId": "UTC"},
            }
        )
        assert refused_tz is not None
        assert "determinism_locked" in refused_tz["error"]["message"]
        assert s1.snapshot()["refusal_counts"].get("determinism_locked", 0) == 1

        # Second independent session produces bit-for-bit identical outputs.
        s2.start()
        s2.arm_determinism(cfg)
        s2.navigate(url, wait_seconds=0.3)
        sample_2 = s2.evaluate("window.__detSample", internal=True)
        assert sample_2 == sample_1

        # Resetting s1 clears refusals AND re-arms determinism so post-reset sample matches identically.
        s1.reset()
        assert s1.snapshot()["refusals"] == []
        s1.navigate(url, wait_seconds=0.3)
        sample_after_reset = s1.evaluate("window.__detSample", internal=True)
        assert sample_after_reset == sample_1
    finally:
        s1.close()
        s2.close()
        server.shutdown()
        server.server_close()
