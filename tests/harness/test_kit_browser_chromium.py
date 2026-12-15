"""The kit's browser against a real Chromium: each condition its bound rests on, tried.

Skipped where no Chromium is found (``ALK_CHROMIUM``, or ``alk-chromium`` on the path, as in the
hosted image).
"""

from __future__ import annotations

import asyncio
import json
import socket
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib import request

import pytest

from fi.alk.harness.kit_browser import KitBrowser, chromium_binary
from fi.alk.harness.world_door import MemoryLog

websockets = pytest.importorskip("websockets")
BINARY = chromium_binary()
pytestmark = pytest.mark.skipif(
    BINARY is None, reason="no Chromium: set ALK_CHROMIUM or put alk-chromium on PATH"
)


class _Page(BaseHTTPRequestHandler):
    def log_message(self, *_args: object) -> None:
        return

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        content = f"<html><body>page {self.path}</body></html>".encode()
        self.send_response(200)
        self.send_header("content-type", "text/html")
        self.send_header("content-length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)


@pytest.fixture(scope="module")
def site():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Page)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield server
    finally:
        server.shutdown()


def _launch(argv, cwd, env, log_path):
    log = open(log_path, "ab")
    try:
        return subprocess.Popen(
            argv, cwd=cwd, env=env, stdout=log, stderr=subprocess.STDOUT
        )
    finally:
        log.close()


def _stop(handle) -> None:
    handle.kill()
    handle.wait(10)


@pytest.fixture(scope="module")
def browser(site, tmp_path_factory):
    """One browser for the module, allowed `shop.test` only, which its proxy reaches on the local page server."""

    def connect(host: str, port: int) -> socket.socket:
        if host == "shop.test":
            return socket.create_connection(("127.0.0.1", site.server_port), timeout=5)
        raise OSError(f"no route to {host}")

    root = tmp_path_factory.mktemp("browser")
    log = MemoryLog()
    kit = KitBrowser(
        binary=BINARY,
        sites=["shop.test"],
        log=log,
        directory=root / "w0",
        state_path=root / "w0.json",
        connect=connect,
    )
    kit.start()
    try:
        yield kit, log
    finally:
        kit.close()


class _Tab:
    """One page of the browser, driven over the DevTools protocol through the relay, as an agent would."""

    def __init__(self, ws) -> None:
        self.ws = ws
        self.next = 0
        self.session = None
        self.last: list[str] = []

    async def call(
        self, method: str, params: dict | None = None, *, session: bool = True
    ) -> dict:
        self.next += 1
        message = {"id": self.next, "method": method, "params": params or {}}
        if session and self.session:
            message["sessionId"] = self.session
        await self.ws.send(json.dumps(message))
        while True:
            answer = json.loads(await self.ws.recv())
            if answer.get("id") == self.next:
                return answer

    async def open(self, url: str) -> str:
        """The page's text once it has loaded and shows some, or as it stands after 10 s: a cold browser on a CI
        runner can take longer than the second a page takes here."""
        await self.call("Page.navigate", {"url": url})
        await asyncio.sleep(1.0)
        deadline = time.monotonic() + 10
        while True:
            found = await self.call(
                "Runtime.evaluate",
                {
                    "expression": "[document.readyState, document.body ? document.body.innerText : '',"
                    " location.href, document.documentElement ? document.documentElement.outerHTML.slice(0, 600) : '']",
                    "returnByValue": True,
                },
            )
            state, text, *where = found["result"]["result"].get("value") or [
                "",
                "",
                "",
                "",
            ]
            # Where the tab ended, for a failure's message: its address, its state and the start of its page.
            self.last = [*where[:1], state, *where[1:]]
            if (state == "complete" and text) or time.monotonic() >= deadline:
                return str(text)
            await asyncio.sleep(0.25)


async def _drive(cdp_url: str, steps):
    with request.urlopen(f"{cdp_url}/json/version", timeout=5) as answer:
        address = json.loads(answer.read())["webSocketDebuggerUrl"]
    async with websockets.connect(address, max_size=None) as ws:
        page = _Tab(ws)
        target = await page.call(
            "Target.createTarget", {"url": "about:blank"}, session=False
        )
        attached = await page.call(
            "Target.attachToTarget",
            {"targetId": target["result"]["targetId"], "flatten": True},
            session=False,
        )
        page.session = attached["result"]["sessionId"]
        return await steps(page)


def _run(kit, steps):
    return asyncio.run(_drive(kit.cdp_url, steps))


def test_the_browser_opens_its_site_and_refuses_another_which_is_logged_as_the_agent_s(
    browser,
) -> None:
    kit, log = browser
    before = len(log.rows())

    async def steps(page):
        return (
            await page.open("http://shop.test/cart"),
            await page.open("http://www.example.com/"),
            page.last,
        )

    shop, other, where = _run(kit, steps)
    assert "page /cart" in shop
    # The proxy refuses with its own 403 page; Chromium as the hosted image pins it shows its own error page for it
    # instead (an older build shows the proxy's text). Either way the agent's page is not the site's.
    assert "outside the test world" in other or where[:1] == [
        "chrome-error://chromewebdata/"
    ], where
    hosts = [row["arguments"]["host"] for row in log.rows()[before:]]
    assert hosts.count("www.example.com") >= 1
    assert {row["arguments"]["via"] for row in log.rows()[before:]} == {"browser"}


def test_a_page_on_loopback_cannot_be_opened_from_the_browser(browser, site) -> None:
    kit, _ = browser

    async def steps(page):
        return [
            await page.open(f"http://127.0.0.1:{site.server_port}/secret"),
            await page.open(f"http://localhost:{site.server_port}/secret"),
        ]

    for shown in _run(kit, steps):
        assert "page /secret" not in shown


def test_an_idle_browser_asks_for_nothing_the_agent_would_be_blamed_for(
    browser,
) -> None:
    kit, log = browser
    before = len(log.rows())

    async def steps(page):
        await page.open("http://shop.test/")
        await asyncio.sleep(10)

    _run(kit, steps)
    assert [
        (row["arguments"]["host"], row["arguments"]["method"])
        for row in log.rows()[before:]
    ] == []


@pytest.fixture
def short_dir(tmp_path_factory):
    """A folder of its own with a short path: a test's own tmp_path on a Linux runner leaves too little room for
    Chromium's socket under the profile."""
    return tmp_path_factory.mktemp("kb")


def test_a_browser_no_client_holds_asks_for_nothing_on_its_own(short_dir) -> None:
    # With no client, nothing reaches the proxy but the browser's own housekeeping, so a refusal while the browser
    # runs is always the work of a client, however it reached the browser.
    log = MemoryLog()
    kit = KitBrowser(
        binary=BINARY,
        sites=["shop.test"],
        log=log,
        directory=short_dir / "w0",
        state_path=short_dir / "w0.json",
        connect=lambda host, port: (_ for _ in ()).throw(
            OSError(f"no route to {host}")
        ),
    )
    kit.start()
    try:
        time.sleep(15)
    finally:
        kit.close()
    assert log.rows() == []


def test_a_browser_under_a_work_folder_longer_than_a_socket_s_path_starts(
    tmp_path,
) -> None:
    # Chromium's socket goes under its temporary folder, which is the kit's own and short, whatever the work folder.
    directory = (
        tmp_path / ("a_long_work_folder_" * 6) / "worlds" / "w0" / ".kit-browser"
    )
    assert len(str(directory)) > 107
    kit = KitBrowser(
        binary=BINARY,
        sites=["shop.test"],
        log=MemoryLog(),
        directory=directory,
        state_path=tmp_path / "w0.json",
        connect=lambda host, port: (_ for _ in ()).throw(
            OSError(f"no route to {host}")
        ),
    )
    try:
        kit.start()
        assert kit.browser_session is not None and kit.browser_session.is_alive()
        with request.urlopen(f"{kit.cdp_url}/json/version", timeout=10) as answer:
            assert "Browser" in json.loads(answer.read())
    finally:
        kit.close()


def test_each_start_is_a_browser_that_remembers_nothing_at_the_same_address(
    browser,
) -> None:
    kit, _ = browser

    async def set_cookie(page):
        await page.open("http://shop.test/")
        await page.call(
            "Runtime.evaluate",
            {"expression": "document.cookie = 'seen=1; max-age=3600'"},
        )
        found = await page.call("Runtime.evaluate", {"expression": "document.cookie"})
        return found["result"]["result"]["value"]

    async def read_cookie(page):
        await page.open("http://shop.test/")
        found = await page.call("Runtime.evaluate", {"expression": "document.cookie"})
        return found["result"]["result"]["value"]

    assert _run(kit, set_cookie) == "seen=1"
    address = kit.cdp_url
    kit.start()
    assert kit.cdp_url == address
    assert not kit._tracker.attached()
    assert _run(kit, read_cookie) == ""
    assert kit._tracker.attached()


def test_the_browser_starts_through_the_kit_s_own_process_runner(short_dir) -> None:
    kit = KitBrowser(
        binary=BINARY,
        sites=["shop.test"],
        log=MemoryLog(),
        directory=short_dir / "w0",
        state_path=short_dir / "w0.json",
    )
    try:
        kit.start()
        port = kit.cdp_proxy.port
        with request.urlopen(f"{kit.cdp_url}/json/version", timeout=5) as answer:
            version = json.loads(answer.read())
    finally:
        kit.close()
    assert version["webSocketDebuggerUrl"].startswith(f"ws://127.0.0.1:{port}/")


def test_real_chromium_opens_taskly_simulated_site_commits_writes_and_blocks_direct_and_https(
    short_dir,
) -> None:
    """Real Chromium against the Taskly 1.0 SPA routed via BrowserProxy (stdlib SQLite, zero optional extras):
    - `http://app.taskly.test/` stays on http (`HttpsUpgrades` disabled) and loads Seed A via injected key;
    - toggling an open todo commits a write and produces a state diff (`open` -> `done`);
    - deleting a completed todo is refused by the world rule and leaves the row intact;
    - direct unproxied HTTP access to the site server fails 403 + `site_direct_access`;
    - `https://app.taskly.test/` terminates TLS via per-world `SiteTls` + Chromium SPKI pinning
      and loads Taskly cleanly over HTTPS without logging `egress_blocked`;
    - external hosts (`http://` and `https://`) are refused as `egress_blocked` (`via: browser`)."""
    import hmac
    from http.server import HTTPServer
    from pathlib import Path

    from fi.alk import environments
    from fi.alk.environments import designed
    from fi.alk.harness.releases import SITE_KEY_HEADER, WORLD
    from fi.alk.harness.world.snapshot import restore
    from fi.alk.harness.world_snapshot import Snapshot, diff

    taskly_src = Path(environments.__file__).parent / "taskly_site"
    env_dir = short_dir / "taskly_env"
    designed.build_environment(taskly_src, env_dir)
    site_root = (env_dir / "site").resolve()
    site_key = "chromium-taskly-lease-key"

    content_types = {
        ".html": "text/html; charset=utf-8",
        ".css": "text/css; charset=utf-8",
        ".js": "application/javascript; charset=utf-8",
    }

    action_trace: list[dict] = []
    ready_event = threading.Event()
    server_holder: list[HTTPServer] = []
    world_holder: list = []

    def _snapshot_sqlite(world) -> Snapshot:
        tables: dict[str, dict[str, dict]] = {}
        for table in ("taskly_users", "taskly_lists", "taskly_todo_items"):
            cursor = world.store.connection.execute(f"SELECT * FROM {table}")
            cols = [col[0] for col in cursor.description]
            tables[table] = {
                json.dumps({"id": row_dict["id"]}, sort_keys=True): row_dict
                for row_dict in (
                    dict(zip(cols, row, strict=True)) for row in cursor.fetchall()
                )
            }
        return Snapshot(tables=tables, skipped=())

    def _serve_taskly() -> None:
        # Single-threaded HTTPServer keeps the restored SQLite connection on its creating thread.
        world = restore(env_dir / WORLD)
        world_holder.append(world)
        before_snap = _snapshot_sqlite(world)
        world_holder.append(before_snap)

        class _TasklyHandler(BaseHTTPRequestHandler):
            def log_message(self, *_args: object) -> None:
                return

            def _send(self, status: int, body: bytes, media: str) -> None:
                self.send_response(status)
                self.send_header("content-type", media)
                self.send_header("content-security-policy", "default-src 'self'")
                self.send_header("cache-control", "no-store")
                self.send_header("x-content-type-options", "nosniff")
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _require_key(self) -> bool:
                provided = self.headers.get(SITE_KEY_HEADER) or ""
                if provided and hmac.compare_digest(provided, site_key):
                    return True
                action_trace.append(
                    {
                        "name": "site_direct_access",
                        "outcome": "refused",
                        "refusal_code": "site_direct_access",
                        "path": self.path,
                    }
                )
                self._send(
                    403,
                    b'{"ok":false,"error":"Direct access to the simulated site is refused."}',
                    "application/json",
                )
                return False

            def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
                if not self._require_key():
                    return
                rel = self.path.split("?", 1)[0].lstrip("/") or "index.html"
                candidate = (site_root / rel).resolve()
                if not candidate.is_file():
                    candidate = site_root / "index.html"
                media = content_types.get(candidate.suffix, "application/octet-stream")
                self._send(200, candidate.read_bytes(), media)

            def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
                if not self._require_key():
                    return
                if not self.path.startswith("/api/"):
                    self._send(404, b'{"ok":false}', "application/json")
                    return
                tool = self.path[len("/api/") :].strip("/")
                length = int(self.headers.get("content-length") or 0)
                args = json.loads(self.rfile.read(length) or b"{}")
                outcome = world.call(tool, args)
                effect = "read" if tool == "taskly_list_todos" else "write"
                if outcome.ok:
                    action_trace.append(
                        {"name": tool, "outcome": "committed", "effect": effect}
                    )
                    payload = json.dumps(
                        {"ok": True, "result": outcome.result}
                    ).encode()
                    self._send(200, payload, "application/json")
                else:
                    action_trace.append(
                        {
                            "name": tool,
                            "outcome": "refused",
                            "effect": effect,
                            "error": outcome.error,
                        }
                    )
                    payload = json.dumps({"ok": False, "error": outcome.error}).encode()
                    self._send(422, payload, "application/json")

        httpd = HTTPServer(("127.0.0.1", 0), _TasklyHandler)
        server_holder.append(httpd)
        ready_event.set()
        try:
            httpd.serve_forever(poll_interval=0.05)
        finally:
            world_holder.append(_snapshot_sqlite(world))
            world.close()

    server_thread = threading.Thread(target=_serve_taskly, daemon=True)
    server_thread.start()
    assert ready_event.wait(10), "taskly test server did not start"
    taskly_port = server_holder[0].server_port

    log = MemoryLog()
    kit = KitBrowser(
        binary=BINARY,
        sites=[],
        routes={"app.taskly.test": (taskly_port, site_key)},
        log=log,
        directory=short_dir / "taskly-browser",
        state_path=short_dir / "taskly-browser.json",
    )
    kit.start()
    try:

        async def steps(page):
            # 1. Open http://app.taskly.test/ and wait for Taskly Seed A todos to render.
            await page.open("http://app.taskly.test/")
            deadline = time.monotonic() + 10.0
            loaded_href = ""
            while time.monotonic() < deadline:
                found = await page.call(
                    "Runtime.evaluate",
                    {
                        "expression": "[location.href, document.querySelectorAll('.todo-row').length, "
                        "document.body ? document.body.innerText : '']",
                        "returnByValue": True,
                    },
                )
                href, count, body_text = found["result"]["result"].get("value") or [
                    "",
                    0,
                    "",
                ]
                if count == 120 and "Pay rent" in body_text:
                    loaded_href = href
                    break
                await asyncio.sleep(0.15)
            assert loaded_href == "http://app.taskly.test/", (
                f"unexpected href: {loaded_href!r}"
            )
            writes_after_load = [r for r in action_trace if r.get("effect") == "write"]
            assert writes_after_load == []

            # 2. Tick open todo t-001 ('Pay rent') via UI checkbox -> committed write.
            await page.call(
                "Runtime.evaluate",
                {
                    "expression": "document.querySelector('input.todo-toggle[data-id=\"t-001\"]').click()",
                    "returnByValue": True,
                },
            )
            deadline = time.monotonic() + 10.0
            banner_after_toggle = ""
            while time.monotonic() < deadline:
                found = await page.call(
                    "Runtime.evaluate",
                    {
                        "expression": "document.getElementById('banner').textContent",
                        "returnByValue": True,
                    },
                )
                banner_after_toggle = str(found["result"]["result"].get("value") or "")
                if "Updated t-001 to done." in banner_after_toggle:
                    break
                await asyncio.sleep(0.1)
            assert "Updated t-001 to done." in banner_after_toggle

            # 3. Click Delete on completed todo t-003 -> refused by world rule.
            await page.call(
                "Runtime.evaluate",
                {
                    "expression": "document.querySelector('button.todo-delete[data-id=\"t-003\"]').click()",
                    "returnByValue": True,
                },
            )
            deadline = time.monotonic() + 10.0
            banner_after_delete = ""
            while time.monotonic() < deadline:
                found = await page.call(
                    "Runtime.evaluate",
                    {
                        "expression": "document.getElementById('banner').textContent",
                        "returnByValue": True,
                    },
                )
                banner_after_delete = str(found["result"]["result"].get("value") or "")
                if banner_after_delete and "Updated t-001" not in banner_after_delete:
                    break
                await asyncio.sleep(0.1)
            assert "cannot be deleted" in banner_after_delete.lower()

            # 4. Navigating to https://app.taskly.test/ terminates TLS via per-world SiteTls + SPKI pinning
            # and loads Taskly cleanly over HTTPS (with X-ALK-Site-Key injected by BrowserProxy).
            https_text = await page.open("https://app.taskly.test/")
            https_where = list(page.last)

            # 5. Re-opening http://app.taskly.test/ still loads cleanly, and external HTTP/HTTPS hosts fail closed.
            reopened = await page.open("http://app.taskly.test/")
            external = await page.open("http://www.example.com/")
            external_where = list(page.last)
            external_https = await page.open("https://www.example.com/")
            external_https_where = list(page.last)
            return (
                https_text,
                https_where,
                reopened,
                external,
                external_where,
                external_https,
                external_https_where,
            )

        (
            https_text,
            https_where,
            reopened,
            external,
            external_where,
            external_https,
            external_https_where,
        ) = _run(kit, steps)

        # Direct unproxied request without X-ALK-Site-Key fails 403 + site_direct_access.
        from urllib import error as url_error

        direct_req = request.Request(
            f"http://127.0.0.1:{taskly_port}/api/taskly_set_status",
            data=b'{"todo_id":"t-002","status":"done"}',
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with pytest.raises(url_error.HTTPError) as direct_err:
            request.urlopen(direct_req, timeout=5)
        assert direct_err.value.code == 403
    finally:
        kit.close()
        server_holder[0].shutdown()
        server_thread.join(timeout=5)

    # Assert https://app.taskly.test/ loaded Taskly cleanly over per-world SiteTls, http:// still works,
    # and external HTTP/HTTPS hosts still fail closed.
    assert https_where[:1] == ["https://app.taskly.test/"], f"unexpected https location: {https_where!r}"
    assert "Taskly" in https_text
    assert "Taskly" in reopened
    assert "outside the test world" in external or external_where[:1] == [
        "chrome-error://chromewebdata/"
    ]
    assert "outside the test world" in external_https or external_https_where[:1] == [
        "chrome-error://chromewebdata/"
    ]

    # External host was logged as egress_blocked via browser; app.taskly.test was NEVER logged as egress_blocked.
    blocked_hosts = [row["arguments"]["host"] for row in log.rows()]
    assert blocked_hosts.count("www.example.com") >= 1
    assert blocked_hosts.count("app.taskly.test") == 0
    assert {row["arguments"]["via"] for row in log.rows()} == {"browser"}

    # Action trace recorded reads, 1 committed write, 1 world-rule refusal, and 1 direct-access refusal.
    assert any(
        r["name"] == "taskly_set_status" and r["outcome"] == "committed"
        for r in action_trace
    )
    assert any(
        r["name"] == "taskly_delete_todo" and r["outcome"] == "refused"
        for r in action_trace
    )
    assert any(
        r["name"] == "site_direct_access" and r["outcome"] == "refused"
        for r in action_trace
    )

    # World state diff shows exactly t-001 status open -> done (and t-003 untouched).
    before_snap, after_snap = world_holder[1], world_holder[2]
    state_diff = diff(before_snap, after_snap)
    assert len(state_diff["changes"]) == 1
    [change] = state_diff["changes"]
    assert change["table"] == "taskly_todo_items"
    assert change["key"] == {"id": "t-001"}
    assert change["kind"] == "changed"
    assert change["fields"] == ["status"]
    assert change["before"]["status"] == "open"
    assert change["after"]["status"] == "done"
