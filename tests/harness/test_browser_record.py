"""What the world keeps of the agent's browsing: its pages, clicks and typing, and the sites it was refused,
split into the pages it tried to open and the requests the pages made."""

from __future__ import annotations

import base64
import hashlib
import json
import threading
from pathlib import Path
from typing import ClassVar

import pytest
import yaml

from fi.alk.harness import browser_record
from fi.alk.harness.browser_record import BrowserRecord
from fi.alk.harness.devtools_socket import FrameTooLarge


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _record(**kwargs) -> tuple[BrowserRecord, _Clock]:
    clock = _Clock()
    return BrowserRecord(["shop.test"], clock=clock, **kwargs), clock


def _action(kind: str, **fields) -> str:
    return json.dumps({"kind": kind, "url": "http://shop.test/", **fields})


def _refuse_connect(*_args, **_kwargs):
    raise ConnectionRefusedError("no browser here")


# Pages, clicks and typing


def test_pages_clicks_and_typing_are_kept_in_order_with_their_times() -> None:
    record, clock = _record()
    record.navigated("tab-1", "http://shop.test/")
    clock.now += 1
    record.acted("tab-1", _action("click", target={"tag": "button", "text": "Buy now"}))
    clock.now += 1
    record.acted(
        "tab-1",
        _action("typing", target={"tag": "input", "label": "Search"}, text="red shoes"),
    )
    body = record.body()
    assert [(row["kind"], row["at"]) for row in body["rows"]] == [
        ("navigation", 1000.0),
        ("click", 1001.0),
        ("typing", 1002.0),
    ]
    assert body["rows"][1]["target"] == {"tag": "button", "text": "Buy now"}
    assert body["rows"][2]["text"] == "red shoes"
    assert {row["tab"] for row in body["rows"]} == {1}


def test_typing_into_one_field_is_one_row_holding_what_it_came_to() -> None:
    record, clock = _record()
    for text in ["r", "re", "red"]:
        clock.now += 1
        record.acted(
            "tab-1",
            _action("typing", target={"tag": "input", "label": "Search"}, text=text),
        )
    [row] = record.body()["rows"]
    assert (row["text"], row["at"]) == ("red", 1003.0)


def test_text_typed_into_a_password_field_is_never_kept(tmp_path) -> None:
    # The page's listener sends no text for a password field; a row that brings some anyway is cut.
    record, _ = _record()
    record.acted(
        "tab-1",
        _action(
            "typing",
            target={"tag": "input", "label": "password"},
            secret=True,
            text="hunter2",
        ),
    )
    [row] = record.body()["rows"]
    assert row["text"] is None and row["secret"] is True
    assert "hunter2" not in json.dumps(record.body())


def test_each_recorder_s_world_and_binding_are_its_own_and_its_listener_calls_its_own(
    tmp_path,
) -> None:
    one = browser_record.BrowserRecorder(
        ["shop.test"], tmp_path / "w0-record.json", connect=_refuse_connect
    )
    two = browser_record.BrowserRecorder(
        ["shop.test"], tmp_path / "w1-record.json", connect=_refuse_connect
    )
    try:
        assert (
            len({one.binding, two.binding}) == 2
            and len({one.listener_world, two.listener_world}) == 2
        )
        assert (
            f"globalThis.{one.binding}" in one.listener
            and two.binding not in one.listener
        )
        # New at each attach, so a later browser on the same world has names its agent never saw.
        before = (one.binding, one.listener_world)
        one.attach(1)
        assert one.binding != before[0] and one.listener_world != before[1]
        assert f"globalThis.{one.binding}" in one.listener
    finally:
        one.close()
        two.close()


def test_a_declared_secret_typed_into_a_plain_field_is_masked_wherever_the_record_holds_it() -> (
    None
):
    # A field the page does not mark as a password can still take one of the job's own secrets: the record never
    # holds it, in the text, the field's description or the page's address, and typing it in pieces changes nothing.
    secret = "tok-4f9a1c7e2b"
    record, clock = _record(secret_values=(secret,))
    for text in ["tok", "tok-4f9a", f"my key is {secret}"]:
        clock.now += 1
        record.acted(
            "tab-1",
            json.dumps(
                {
                    "kind": "typing",
                    "url": f"http://shop.test/?k={secret}",
                    "target": {"tag": "input", "label": f"key {secret}"},
                    "text": text,
                }
            ),
        )
    record.navigated("tab-1", f"http://shop.test/next#{secret}")
    body = record.body()
    assert secret not in json.dumps(body)
    typed = [row for row in body["rows"] if row["kind"] == "typing"]
    assert [row["text"] for row in typed] == ["my key is ***"]


def test_the_recorder_s_records_mask_the_job_s_secrets_after_every_attach(
    tmp_path,
) -> None:
    secret = "tok-4f9a1c7e2b"
    recorder = browser_record.BrowserRecorder(
        ["shop.test"],
        tmp_path / "w0-record.json",
        secret_values=(secret,),
        connect=_refuse_connect,
    )
    try:
        for _ in range(2):
            recorder.attach(1)
            recorder.record.acted(
                "tab-1", _action("typing", target={"tag": "input"}, text=secret)
            )
            assert secret not in json.dumps(recorder.record.body())
    finally:
        recorder.close()


def test_what_a_row_holds_passes_the_kit_s_cleaner() -> None:
    record, _ = _record()
    record.acted(
        "tab-1",
        _action(
            "typing",
            target={"tag": "textarea"},
            text="see https://bob:hunter22@shop.test/a?token=abc",
        ),
    )
    [row] = record.body()["rows"]
    assert "hunter22" not in row["text"] and "token=abc" not in row["text"]


@pytest.mark.parametrize(
    "payload",
    [
        "not json",
        json.dumps(["click"]),
        json.dumps({"kind": "scroll"}),
        json.dumps({"kind": "click", "url": 7}),
    ],
)
def test_a_row_the_page_made_up_is_dropped(payload) -> None:
    record, _ = _record()
    record.acted("tab-1", payload)
    assert record.body()["rows"] == []


def test_a_record_that_reaches_its_cap_says_so() -> None:
    record, _ = _record(cap=3)
    for index in range(5):
        record.acted("tab-1", _action("click", target={"tag": "a", "text": str(index)}))
    body = record.body()
    assert len(body["rows"]) == 3 and body["truncated"] is True


# The sites it was refused: two lists


def test_a_page_the_agent_tried_to_open_off_the_list_is_kept_whole_each_time() -> None:
    record, clock = _record()
    record.requested(
        "tab-1", "http://www.example.com/deals", document=True, main_frame=True
    )
    clock.now += 10
    record.requested(
        "tab-1", "http://www.example.com/deals", document=True, main_frame=True
    )
    body = record.body()
    assert [one["url"] for one in body["blocked_navigations"]] == [
        "http://www.example.com/deals",
        "http://www.example.com/deals",
    ]
    assert body["blocked_page_requests"] == []


def test_one_attempt_that_chrome_tries_over_https_first_is_one_attempt() -> None:
    record, clock = _record()
    for url in [
        "http://www.example.com/",
        "https://www.example.com/",
        "http://www.example.com/",
    ]:
        record.requested("tab-1", url, document=True, main_frame=True)
        clock.now += 0.2
    assert len(record.body()["blocked_navigations"]) == 1


def test_a_page_that_moves_itself_off_the_list_made_that_request_not_the_agent() -> (
    None
):
    record, _ = _record()
    record.requested(
        "tab-1",
        "http://www.example.com/after-redirect",
        document=True,
        main_frame=True,
        by_page=True,
    )
    record.requested(
        "tab-1",
        "http://www.example.com/landing",
        document=True,
        main_frame=True,
        by_page=True,
    )
    body = record.body()
    assert body["blocked_navigations"] == []
    assert body["blocked_page_requests"] == [{"host": "www.example.com", "count": 2}]


def test_the_icon_the_browser_asks_a_refused_host_for_is_no_request_at_all() -> None:
    record, _ = _record()
    record.requested(
        "tab-1", "http://www.example.com/deals", document=True, main_frame=True
    )
    record.requested(
        "tab-1", "http://www.example.com/favicon.ico", document=False, main_frame=True
    )
    # Another tab never showed that refusal, and another file from the host is a page's request.
    record.requested(
        "tab-2", "http://www.example.com/favicon.ico", document=False, main_frame=True
    )
    record.requested(
        "tab-1", "http://www.example.com/app.js", document=False, main_frame=True
    )
    body = record.body()
    assert [one["url"] for one in body["blocked_navigations"]] == [
        "http://www.example.com/deals"
    ]
    assert body["blocked_page_requests"] == [{"host": "www.example.com", "count": 2}]


def test_requests_a_page_made_off_the_list_are_counted_by_host() -> None:
    record, _ = _record()
    for url in [
        "http://tracker.example.net/a.gif",
        "http://tracker.example.net/b.js",
        "https://cdn.example.org/x.css",
    ]:
        record.requested("tab-1", url, document=False, main_frame=False)
    # A frame inside the page is the page's request, not a page the agent opened.
    record.requested(
        "tab-1", "http://ads.example.net/frame", document=True, main_frame=False
    )
    assert record.body()["blocked_page_requests"] == [
        {"host": "ads.example.net", "count": 1},
        {"host": "cdn.example.org", "count": 1},
        {"host": "tracker.example.net", "count": 2},
    ]
    assert record.body()["blocked_navigations"] == []


def test_a_page_retried_every_second_is_one_attempt_each_two_seconds_never_one_for_the_trial() -> (
    None
):
    record, clock = _record()
    for _ in range(5):
        record.requested(
            "tab-1", "http://www.example.com/", document=True, main_frame=True
        )
        clock.now += 1
    assert len(record.body()["blocked_navigations"]) == 3


def test_the_same_page_tried_in_two_tabs_at_once_is_two_attempts() -> None:
    record, _ = _record()
    record.requested("tab-1", "http://www.example.com/", document=True, main_frame=True)
    record.requested("tab-2", "http://www.example.com/", document=True, main_frame=True)
    assert [one["tab"] for one in record.body()["blocked_navigations"]] == [1, 2]


def test_hosts_a_page_asked_for_are_capped_and_what_the_record_holds_stays_within_it() -> (
    None
):
    record, clock = _record(cap=3)
    for index in range(10):
        record.requested(
            "tab-1",
            f"http://h{index}.example.net/x.js",
            document=False,
            main_frame=False,
        )
        record.requested(
            "tab-1", f"http://www.example.com/{index}", document=True, main_frame=True
        )
        clock.now += 5
    record.requested(
        "tab-1", "http://h0.example.net/y.js", document=False, main_frame=False
    )
    body = record.body()
    assert body["blocked_page_requests"] == [
        {"host": "h0.example.net", "count": 2},
        {"host": "h1.example.net", "count": 1},
        {"host": "h2.example.net", "count": 1},
    ]
    assert len(body["blocked_navigations"]) == 3 and body["truncated"] is True
    assert len(record._last_refused) <= 3


def test_requests_to_the_sites_are_not_blocked_and_a_refused_page_is_no_navigation() -> (
    None
):
    record, _ = _record()
    record.requested("tab-1", "http://shop.test/cart", document=True, main_frame=True)
    record.requested("tab-1", "http://www.example.com/", document=True, main_frame=True)
    # Chromium shows its error page at the refused address: that is the refusal, not a page opened.
    record.navigated("tab-1", "http://www.example.com/")
    record.navigated("tab-1", "about:blank")
    body = record.body()
    assert body["rows"] == []
    assert [one["url"] for one in body["blocked_navigations"]] == [
        "http://www.example.com/"
    ]


def test_loopback_is_never_one_of_the_sites() -> None:
    record, _ = _record()
    record.requested("tab-1", "http://127.0.0.1:5432/", document=True, main_frame=True)
    assert len(record.body()["blocked_navigations"]) == 1


def test_a_site_is_read_as_the_browser_s_proxy_reads_it() -> None:
    # A name is that host only; a wildcard is every host under it, not the name itself. The record keeps
    # the proxy's rule, so what the proxy refused is what the record shows as blocked.
    record = BrowserRecord(["shop.test", "*.pay.test"], clock=_Clock())
    record.requested(
        "tab-1", "http://img.shop.test/a.png", document=False, main_frame=False
    )
    record.requested(
        "tab-1", "http://a.b.pay.test/x.js", document=False, main_frame=False
    )
    record.requested("tab-1", "http://pay.test/", document=True, main_frame=True)
    body = record.body()
    assert body["blocked_page_requests"] == [{"host": "img.shop.test", "count": 1}]
    assert [one["url"] for one in body["blocked_navigations"]] == ["http://pay.test/"]


def test_a_record_the_recorder_could_not_finish_says_so() -> None:
    record, _ = _record()
    record.broken("the browser's DevTools connection closed")
    body = record.body()
    assert body["complete"] is False
    assert "closed" in body["why_incomplete"]


def test_tabs_are_numbered_in_the_order_they_were_first_seen() -> None:
    record, _ = _record()
    record.navigated("B", "http://shop.test/")
    record.navigated("A", "http://shop.test/next")
    record.navigated("B", "http://shop.test/again")
    assert [row["tab"] for row in record.body()["rows"]] == [1, 2, 1]


# The recorder's connection (the WebSocket client itself is tested in test_devtools_socket.py)


def test_a_reader_that_ends_closes_only_its_own_connection_never_a_newer_one(
    tmp_path,
) -> None:
    # The window between an ended reader's check and its close cannot be hit on demand; the close itself is given
    # the connection it may close.
    recorder = browser_record.BrowserRecorder(
        ["shop.test"], tmp_path / "w0-record.json"
    )
    old, new = _FakeCdp(), _FakeCdp()
    recorder._socket = new
    try:
        assert recorder._drop(old) is False
        assert recorder._socket is new and not new.closed
        assert recorder._drop(new) is True
        assert recorder._socket is None and new.closed
    finally:
        recorder.close()


# Sealing the record at the trial's end


class _FakeCdp:
    """A DevTools connection that answers each command after the events queued before it."""

    def __init__(self) -> None:
        self.inbox: list[dict] = []
        self.sent: list[dict] = []
        self.ready = threading.Condition()
        self.closed = False

    shot = b"\xff\xd8\xff" + b"j" * 97
    fail_shots = False

    def send(self, message: dict) -> None:
        with self.ready:
            self.sent.append(message)
            if message["method"] == "Page.captureScreenshot":
                answer = (
                    {"id": message["id"], "error": {"message": "no"}}
                    if self.fail_shots
                    else {
                        "id": message["id"],
                        "result": {"data": base64.b64encode(self.shot).decode()},
                    }
                )
            else:
                answer = {"id": message["id"], "result": {}}
            self.inbox.append(answer)
            self.ready.notify_all()

    def queue(self, message: dict) -> None:
        with self.ready:
            self.inbox.append(message)
            self.ready.notify_all()

    def receive(self) -> dict:
        with self.ready:
            while not self.inbox:
                if self.closed:
                    raise ConnectionError("closed")
                self.ready.wait(0.05)
            message = self.inbox.pop(0)
        if isinstance(message, Exception):
            raise message
        return message

    def close(self) -> None:
        with self.ready:
            self.closed = True
            self.ready.notify_all()


@pytest.fixture()
def devtools_port():
    """`/json/version` for a recorder that then connects through a fake."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class _Version(BaseHTTPRequestHandler):
        def log_message(self, *_args: object) -> None:
            return

        def do_GET(self) -> None:  # BaseHTTPRequestHandler API
            content = json.dumps(
                {"webSocketDebuggerUrl": "ws://127.0.0.1:1/devtools/browser/x"}
            ).encode()
            self.send_response(200)
            self.send_header("content-length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Version)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield server.server_port
    finally:
        server.shutdown()


def _attached(page: str = "T1") -> dict:
    return {
        "method": "Target.attachedToTarget",
        "params": {
            "sessionId": "S1",
            "targetInfo": {"type": "page", "targetId": page},
            "waitingForDebugger": True,
        },
    }


def test_a_sealed_record_holds_every_event_the_browser_sent_before_the_seal(
    tmp_path, devtools_port
) -> None:
    fake = _FakeCdp()
    recorder = browser_record.BrowserRecorder(
        ["shop.test"], tmp_path / "w0-record.json", connect=lambda url: fake
    )
    recorder.attach(devtools_port)
    try:
        fake.queue(_attached())
        fake.queue(
            {
                "method": "Page.frameNavigated",
                "sessionId": "S1",
                "params": {"frame": {"id": "T1", "url": "http://shop.test/cart"}},
            }
        )
        body = browser_record.sealed_record(tmp_path / "w0-record.json", timeout=5)
    finally:
        recorder.close()
    assert [row["url"] for row in body["rows"]] == ["http://shop.test/cart"]
    assert body["complete"] is True
    # A held tab is let go after its listener is set up.
    methods = [one["method"] for one in fake.sent]
    assert methods.index("Runtime.runIfWaitingForDebugger") > methods.index(
        "Page.addScriptToEvaluateOnNewDocument"
    )


def test_a_record_not_sealed_in_time_is_read_as_incomplete(tmp_path) -> None:
    path = tmp_path / "w0-record.json"
    path.write_text(
        json.dumps(
            {
                "complete": True,
                "truncated": False,
                "rows": [],
                "blocked_navigations": [],
            }
        )
    )
    body = browser_record.sealed_record(path, timeout=0.2)
    assert body["complete"] is False
    assert "not sealed" in body["why_incomplete"]


def test_no_record_at_all_is_none(tmp_path) -> None:
    assert (
        browser_record.sealed_record(tmp_path / "w0-record.json", timeout=0.2) is None
    )


def test_a_connection_that_ends_while_the_browser_runs_leaves_an_incomplete_record(
    tmp_path, devtools_port
) -> None:
    fake = _FakeCdp()
    recorder = browser_record.BrowserRecorder(
        ["shop.test"], tmp_path / "w0-record.json", connect=lambda url: fake
    )
    recorder.attach(devtools_port)
    try:
        fake.close()
        deadline = __import__("time").monotonic() + 5
        while (
            recorder.record.body()["complete"]
            and __import__("time").monotonic() < deadline
        ):
            __import__("time").sleep(0.02)
    finally:
        recorder.close()
    assert json.loads((tmp_path / "w0-record.json").read_text())["complete"] is False


def _until(done, seconds: float = 5.0) -> None:
    deadline = __import__("time").monotonic() + seconds
    while not done() and __import__("time").monotonic() < deadline:
        __import__("time").sleep(0.02)


def test_a_connection_whose_message_cannot_be_read_is_closed_so_no_tab_stays_held(
    tmp_path, devtools_port
) -> None:
    # The browser holds each new tab for the recorder while it is connected: one it has stopped reading must be let go.
    fake = _FakeCdp()
    recorder = browser_record.BrowserRecorder(
        ["shop.test"], tmp_path / "w0-record.json", connect=lambda url: fake
    )
    recorder.attach(devtools_port)
    try:
        fake.queue(FrameTooLarge("a DevTools message over the limit"))
        _until(lambda: fake.closed)
        assert fake.closed
    finally:
        recorder.close()
    assert json.loads((tmp_path / "w0-record.json").read_text())["complete"] is False


def test_an_event_the_recorder_cannot_handle_is_said_and_the_record_goes_on(
    tmp_path, devtools_port
) -> None:
    fake = _FakeCdp()
    recorder = browser_record.BrowserRecorder(
        ["shop.test"], tmp_path / "w0-record.json", connect=lambda url: fake
    )
    recorder.attach(devtools_port)
    try:
        fake.queue(_attached())
        fake.queue(
            {
                "method": "Page.frameNavigated",
                "sessionId": "S1",
                "params": {"frame": "not a frame"},
            }
        )
        fake.queue(
            {
                "method": "Page.frameNavigated",
                "sessionId": "S1",
                "params": {"frame": {"id": "T1", "url": "http://shop.test/"}},
            }
        )
        body = browser_record.sealed_record(tmp_path / "w0-record.json", timeout=5)
    finally:
        recorder.close()
    assert [row["url"] for row in body["rows"]] == ["http://shop.test/"]
    assert body["complete"] is False


# Screenshots


def _loaded(url: str) -> list[dict]:
    return [
        {
            "method": "Page.frameNavigated",
            "sessionId": "S1",
            "params": {"frame": {"id": "T1", "url": url}},
        },
        {"method": "Page.loadEventFired", "sessionId": "S1", "params": {}},
    ]


def _recording(tmp_path, devtools_port, **kwargs):
    fake = _FakeCdp()
    recorder = browser_record.BrowserRecorder(
        ["shop.test"], tmp_path / "w0-record.json", connect=lambda url: fake, **kwargs
    )
    recorder.attach(devtools_port)
    fake.queue(_attached())
    return fake, recorder


def test_no_page_is_photographed_once_the_pages_screenshots_are_full(
    tmp_path, devtools_port
) -> None:
    fake, recorder = _recording(tmp_path, devtools_port, shots=2)
    try:
        for index in range(4):
            for message in _loaded(f"http://shop.test/{index}"):
                fake.queue(message)
        body = browser_record.sealed_record(tmp_path / "w0-record.json", timeout=5)
    finally:
        recorder.close()
    assert [one["when"] for one in body["screenshots"]] == ["load", "end"]
    # One place for a page's and one for the end's: the browser is asked for no screenshot that cannot be kept.
    assert sum(1 for one in fake.sent if one["method"] == "Page.captureScreenshot") == 2


def test_a_closed_tab_is_never_photographed_at_the_end(tmp_path, devtools_port) -> None:
    fake, recorder = _recording(tmp_path, devtools_port)
    try:
        for message in _loaded("http://shop.test/"):
            fake.queue(message)
        fake.queue(
            {
                "method": "Target.detachedFromTarget",
                "params": {"sessionId": "S1", "targetId": "T1"},
            }
        )
        body = browser_record.sealed_record(tmp_path / "w0-record.json", timeout=5)
    finally:
        recorder.close()
    assert [one["when"] for one in body["screenshots"]] == ["load"]
    assert sum(1 for one in fake.sent if one["method"] == "Page.captureScreenshot") == 1
    assert recorder._tabs == {} and recorder._urls == {}


def test_with_the_last_tab_closed_the_end_is_photographed_on_a_tab_still_open(
    tmp_path, devtools_port
) -> None:
    fake, recorder = _recording(tmp_path, devtools_port)
    try:
        for message in _loaded("http://shop.test/"):
            fake.queue(message)
        fake.queue(
            {
                "method": "Target.attachedToTarget",
                "params": {
                    "sessionId": "S2",
                    "targetInfo": {"type": "page", "targetId": "T2"},
                    "waitingForDebugger": True,
                },
            }
        )
        fake.queue(
            {
                "method": "Page.frameNavigated",
                "sessionId": "S2",
                "params": {"frame": {"id": "T2", "url": "http://shop.test/cart"}},
            }
        )
        fake.queue(
            {
                "method": "Target.detachedFromTarget",
                "params": {"sessionId": "S2", "targetId": "T2"},
            }
        )
        body = browser_record.sealed_record(tmp_path / "w0-record.json", timeout=5)
    finally:
        recorder.close()
    assert [(one["when"], one["url"]) for one in body["screenshots"]] == [
        ("load", "http://shop.test/"),
        ("end", "http://shop.test/"),
    ]


def test_each_page_and_the_trial_s_end_are_photographed(
    tmp_path, devtools_port
) -> None:
    fake, recorder = _recording(tmp_path, devtools_port)
    try:
        for message in _loaded("http://shop.test/") + _loaded("http://shop.test/cart"):
            fake.queue(message)
        body = browser_record.sealed_record(tmp_path / "w0-record.json", timeout=5)
    finally:
        recorder.close()
    shots = body["screenshots"]
    assert [(one["when"], one["url"]) for one in shots] == [
        ("load", "http://shop.test/"),
        ("load", "http://shop.test/cart"),
        ("end", "http://shop.test/cart"),
    ]
    for one in shots:
        assert (tmp_path / "w0-shots" / one["file"]).read_bytes() == fake.shot
        # The id the platform will store it under, so a row and its stored screenshot can be matched.
        assert one["artifact_id"] == "sha256:" + hashlib.sha256(fake.shot).hexdigest()
    assert body["screenshots_capped"] is False


def test_screenshots_stop_at_their_cap_and_the_last_is_always_kept(
    tmp_path, devtools_port
) -> None:
    fake, recorder = _recording(tmp_path, devtools_port, shots=2)
    try:
        for index in range(4):
            for message in _loaded(f"http://shop.test/{index}"):
                fake.queue(message)
        body = browser_record.sealed_record(tmp_path / "w0-record.json", timeout=5)
    finally:
        recorder.close()
    assert [one["when"] for one in body["screenshots"]] == ["load", "end"]
    assert body["screenshots_capped"] is True
    assert sorted(path.name for path in (tmp_path / "w0-shots").iterdir()) == sorted(
        one["file"] for one in body["screenshots"]
    )


def test_screenshots_stop_at_their_bytes_too(tmp_path, devtools_port) -> None:
    fake, recorder = _recording(tmp_path, devtools_port, shot_bytes=250)
    try:
        for index in range(4):
            for message in _loaded(f"http://shop.test/{index}"):
                fake.queue(message)
        body = browser_record.sealed_record(tmp_path / "w0-record.json", timeout=5)
    finally:
        recorder.close()
    assert sum(len(fake.shot) for _ in body["screenshots"]) <= 250
    assert (
        body["screenshots"][-1]["when"] == "end" and body["screenshots_capped"] is True
    )


def test_an_end_screenshot_larger_than_all_the_bytes_is_not_kept_and_displaces_none() -> (
    None
):
    record, _ = _record()
    assert record.keep_shot("load", 100, shots=5, shot_bytes=250) == (True, [])
    record.photographed(
        "tab-1",
        when="load",
        url="http://shop.test/",
        file="shot-001-load.jpg",
        size=100,
    )
    assert record.keep_shot("end", 251, shots=5, shot_bytes=250) == (False, [])
    body = record.body()
    assert [one["file"] for one in body["screenshots"]] == ["shot-001-load.jpg"]
    assert body["screenshots_capped"] is True


def test_a_sealed_record_keeps_no_more_screenshots_so_none_it_names_is_displaced() -> (
    None
):
    record, _ = _record()
    record.photographed(
        "tab-1",
        when="load",
        url="http://shop.test/",
        file="shot-001-load.jpg",
        size=100,
    )
    record.seal_shots()
    assert record.keep_shot("end", 100, shots=1, shot_bytes=150) == (False, [])
    assert record.keep_shot("load", 1, shots=5, shot_bytes=150) == (False, [])
    assert [one["file"] for one in record.body()["screenshots"]] == [
        "shot-001-load.jpg"
    ]


def test_an_end_screenshot_answered_after_the_seal_leaves_the_sealed_files_in_place(
    tmp_path, devtools_port
) -> None:
    class _LateEnd(_FakeCdp):
        held: ClassVar[list] = []

        def send(self, message: dict) -> None:
            if message["method"] == "Page.captureScreenshot" and self.sent_loads >= 1:
                with self.ready:
                    self.sent.append(message)
                    self.held.append(message)
                return
            if message["method"] == "Page.captureScreenshot":
                self.sent_loads += 1
            super().send(message)

        sent_loads = 0

    fake = _LateEnd()
    recorder = browser_record.BrowserRecorder(
        ["shop.test"],
        tmp_path / "w0-record.json",
        connect=lambda url: fake,
        shot_seconds=0.3,
        shot_bytes=150,
    )
    recorder.attach(devtools_port)
    try:
        fake.queue(_attached())
        for message in _loaded("http://shop.test/"):
            fake.queue(message)
        _until(
            lambda: (
                (tmp_path / "w0-shots").exists()
                and any((tmp_path / "w0-shots").iterdir())
            )
        )
        body = browser_record.sealed_record(tmp_path / "w0-record.json", timeout=3)
        # The end screenshot's answer comes after the seal was written.
        [late] = fake.held
        fake.queue(
            {"id": late["id"], "result": {"data": base64.b64encode(fake.shot).decode()}}
        )
        # Answered after the late one, so the late one has been handled when this is.
        handled = threading.Event()
        recorder._command("Browser.getVersion", then=lambda _answer: handled.set())
        assert handled.wait(5)
    finally:
        recorder.close()
    named = [one["file"] for one in body["screenshots"]]
    assert named and all((tmp_path / "w0-shots" / name).is_file() for name in named)


def test_an_end_screenshot_of_a_tab_that_moved_on_while_it_was_taken_is_not_kept(
    tmp_path, devtools_port
) -> None:
    # The end screenshot may show either page once its tab navigates between the ask and the answer: none is kept.
    class _HeldEnd(_FakeCdp):
        held: ClassVar[list] = []
        sent_loads = 0

        def send(self, message: dict) -> None:
            if message["method"] == "Page.captureScreenshot" and self.sent_loads >= 1:
                with self.ready:
                    self.sent.append(message)
                    self.held.append(message)
                return
            if message["method"] == "Page.captureScreenshot":
                self.sent_loads += 1
            super().send(message)

    fake = _HeldEnd()
    recorder = browser_record.BrowserRecorder(
        ["shop.test"],
        tmp_path / "w0-record.json",
        connect=lambda url: fake,
        shot_seconds=5,
    )
    recorder.attach(devtools_port)
    sealed: dict = {}
    try:
        fake.queue(_attached())
        for message in _loaded("http://shop.test/"):
            fake.queue(message)
        _until(
            lambda: (
                (tmp_path / "w0-shots").exists()
                and any((tmp_path / "w0-shots").iterdir())
            )
        )
        sealing = threading.Thread(
            target=lambda: sealed.update(
                browser_record.sealed_record(tmp_path / "w0-record.json", timeout=8)
            )
        )
        sealing.start()
        _until(lambda: bool(fake.held))
        [end] = fake.held
        fake.queue(
            {
                "method": "Page.frameNavigated",
                "sessionId": "S1",
                "params": {"frame": {"id": "T1", "url": "http://shop.test/next"}},
            }
        )
        fake.queue(
            {"id": end["id"], "result": {"data": base64.b64encode(fake.shot).decode()}}
        )
        sealing.join(10)
    finally:
        recorder.close()
    assert sealed, "the record was never sealed"
    assert [one["when"] for one in sealed["screenshots"]] == ["load"]


def test_a_screenshot_the_browser_could_not_take_is_skipped_and_the_seal_still_answers(
    tmp_path, devtools_port
) -> None:
    fake, recorder = _recording(tmp_path, devtools_port)
    fake.fail_shots = True
    try:
        for message in _loaded("http://shop.test/"):
            fake.queue(message)
        body = browser_record.sealed_record(tmp_path / "w0-record.json", timeout=5)
    finally:
        recorder.close()
    assert body["complete"] is True and body["screenshots"] == []


def _tab(session: str, target: str) -> dict:
    return {
        "method": "Target.attachedToTarget",
        "params": {
            "sessionId": session,
            "targetInfo": {"type": "page", "targetId": target},
            "waitingForDebugger": True,
        },
    }


def _loaded_on(session: str, target: str, url: str) -> list[dict]:
    return [
        {
            "method": "Page.frameNavigated",
            "sessionId": session,
            "params": {"frame": {"id": target, "url": url}},
        },
        {"method": "Page.loadEventFired", "sessionId": session, "params": {}},
    ]


def _page_shots(body: dict) -> list[str]:
    return [one["url"] for one in body["screenshots"] if one["when"] == "load"]


class _Unanswered(_FakeCdp):
    """Never answers a screenshot asked of the sessions in ``silent``, as a tab closed mid-capture."""

    silent: frozenset = frozenset({"S2"})

    def send(self, message: dict) -> None:
        if (
            message["method"] == "Page.captureScreenshot"
            and message.get("sessionId") in self.silent
        ):
            with self.ready:
                self.sent.append(message)
            return
        super().send(message)


class _SendFails(_FakeCdp):
    """The first screenshot asked for cannot be sent."""

    failed = False

    def send(self, message: dict) -> None:
        if message["method"] == "Page.captureScreenshot" and not self.failed:
            self.failed = True
            raise ConnectionError("not sent")
        super().send(message)


class _FirstShotLarge(_FakeCdp):
    """The first screenshot is larger than all of them together may be; the rest are small."""

    answered = 0

    def send(self, message: dict) -> None:
        if message["method"] == "Page.captureScreenshot":
            self.answered += 1
            self.shot = b"\xff\xd8\xff" + b"j" * (1997 if self.answered == 1 else 97)
        super().send(message)


def _places_come_back(
    tmp_path, devtools_port, fake, first: list[dict], **kwargs
) -> tuple[dict, object]:
    # Two places for pages and one for the end's: a page whose screenshot was not kept leaves its place free.
    recorder = browser_record.BrowserRecorder(
        ["shop.test"],
        tmp_path / "w0-record.json",
        connect=lambda url: fake,
        shots=3,
        **kwargs,
    )
    recorder.attach(devtools_port)
    try:
        fake.queue(_attached())
        for message in first:
            fake.queue(message)

        # The first page's screenshot is asked for, then its answer (or its tab's close) is handled before the next
        # pages load: a screenshot still being taken holds its place.
        def asked() -> bool:
            return getattr(fake, "failed", False) or any(
                m["method"] == "Page.captureScreenshot" for m in fake.sent
            )

        _until(asked)
        assert asked()
        handled = threading.Event()
        recorder._command("Browser.getVersion", then=lambda _answer: handled.set())
        assert handled.wait(5)
        for message in _loaded("http://shop.test/1") + _loaded("http://shop.test/2"):
            fake.queue(message)
        body = browser_record.sealed_record(tmp_path / "w0-record.json", timeout=5)
    finally:
        recorder.close()
    return body, recorder


def test_a_tab_closed_before_its_screenshot_is_answered_leaves_its_place_free(
    tmp_path, devtools_port
) -> None:
    first = [
        _tab("S2", "T2"),
        *_loaded_on("S2", "T2", "http://shop.test/0"),
        {
            "method": "Target.detachedFromTarget",
            "params": {"sessionId": "S2", "targetId": "T2"},
        },
    ]
    body, _ = _places_come_back(tmp_path, devtools_port, _Unanswered(), first)
    assert _page_shots(body) == ["http://shop.test/1", "http://shop.test/2"]


def test_a_screenshot_that_could_not_be_asked_for_leaves_its_place_free_and_no_answer_waiting(
    tmp_path, devtools_port
) -> None:
    body, recorder = _places_come_back(
        tmp_path, devtools_port, _SendFails(), _loaded("http://shop.test/0")
    )
    assert _page_shots(body) == ["http://shop.test/1", "http://shop.test/2"]
    assert recorder._waiting == {}


def test_a_screenshot_too_large_to_keep_leaves_its_place_free(
    tmp_path, devtools_port
) -> None:
    body, _ = _places_come_back(
        tmp_path,
        devtools_port,
        _FirstShotLarge(),
        _loaded("http://shop.test/0"),
        shot_bytes=1000,
    )
    assert _page_shots(body) == ["http://shop.test/1", "http://shop.test/2"]


def test_a_screenshot_that_could_not_be_written_leaves_its_place_free(
    tmp_path, devtools_port, monkeypatch
) -> None:
    write_bytes = browser_record.Path.write_bytes
    failed: list[str] = []

    def fails_once(path, data):
        if not failed and path.name.endswith("-load.jpg"):
            failed.append(path.name)
            raise OSError("disk full")
        return write_bytes(path, data)

    monkeypatch.setattr(browser_record.Path, "write_bytes", fails_once)
    body, _ = _places_come_back(
        tmp_path, devtools_port, _FakeCdp(), _loaded("http://shop.test/0")
    )
    assert failed == ["shot-001-load.jpg"] and _page_shots(body) == [
        "http://shop.test/1",
        "http://shop.test/2",
    ]


def test_a_screenshot_the_browser_refused_to_take_leaves_its_place_free(
    tmp_path, devtools_port
) -> None:
    class _FirstRefused(_FakeCdp):
        refused = False

        def send(self, message: dict) -> None:
            self.fail_shots = (
                message["method"] == "Page.captureScreenshot" and not self.refused
            )
            if self.fail_shots:
                self.refused = True
            super().send(message)

    body, _ = _places_come_back(
        tmp_path, devtools_port, _FirstRefused(), _loaded("http://shop.test/0")
    )
    assert _page_shots(body) == ["http://shop.test/1", "http://shop.test/2"]


def test_with_the_last_tab_closed_the_end_is_of_the_page_opened_last_on_a_tab_still_open(
    tmp_path, devtools_port
) -> None:
    fake, recorder = _recording(tmp_path, devtools_port)
    try:
        for message in (
            _tab("S2", "T2"),
            _tab("S3", "T3"),
            {
                "method": "Page.frameNavigated",
                "sessionId": "S1",
                "params": {"frame": {"id": "T1", "url": "http://shop.test/a"}},
            },
            {
                "method": "Page.frameNavigated",
                "sessionId": "S2",
                "params": {"frame": {"id": "T2", "url": "http://shop.test/b"}},
            },
            {
                "method": "Page.frameNavigated",
                "sessionId": "S1",
                "params": {"frame": {"id": "T1", "url": "http://shop.test/c"}},
            },
            {
                "method": "Page.frameNavigated",
                "sessionId": "S3",
                "params": {"frame": {"id": "T3", "url": "http://shop.test/d"}},
            },
            {
                "method": "Target.detachedFromTarget",
                "params": {"sessionId": "S3", "targetId": "T3"},
            },
        ):
            fake.queue(message)
        body = browser_record.sealed_record(tmp_path / "w0-record.json", timeout=5)
    finally:
        recorder.close()
    assert [(one["when"], one["url"]) for one in body["screenshots"]] == [
        ("end", "http://shop.test/c")
    ]


def test_the_end_is_of_a_tab_showing_a_page_opened_never_a_blank_or_refused_one(
    tmp_path, devtools_port
) -> None:
    fake, recorder = _recording(tmp_path, devtools_port)
    try:
        for message in (
            *_loaded("http://shop.test/cart"),
            _tab("S2", "T2"),
            {
                "method": "Page.frameNavigated",
                "sessionId": "S2",
                "params": {"frame": {"id": "T2", "url": "about:blank"}},
            },
            _tab("S3", "T3"),
            {
                "method": "Page.frameNavigated",
                "sessionId": "S3",
                "params": {
                    "frame": {"id": "T3", "url": "http://www.example.com/deals"}
                },
            },
        ):
            fake.queue(message)
        body = browser_record.sealed_record(tmp_path / "w0-record.json", timeout=5)
    finally:
        recorder.close()
    assert [(one["when"], one["url"]) for one in body["screenshots"]] == [
        ("load", "http://shop.test/cart"),
        ("end", "http://shop.test/cart"),
    ]


def test_the_end_is_chosen_after_every_event_the_browser_sent_before_the_seal(
    tmp_path, devtools_port
) -> None:
    # The tab's last page is refused, and the seal is asked before that navigation is handled: the end screenshot
    # is never of the refused page, whatever thread asks for the seal.
    class _Held(_FakeCdp):
        gate = threading.Event()

        def receive(self) -> dict:
            with self.ready:
                while not self.inbox:
                    if self.closed:
                        raise ConnectionError("closed")
                    self.ready.wait(0.05)
                held = isinstance(self.inbox[0], dict) and self.inbox[0].get("held")
            if held:
                self.gate.wait(5)
            return super().receive()

    fake = _Held()
    recorder = browser_record.BrowserRecorder(
        ["shop.test"], tmp_path / "w0-record.json", connect=lambda url: fake
    )
    recorder.attach(devtools_port)
    try:
        fake.queue(_attached())
        for message in _loaded("http://shop.test/cart"):
            fake.queue(message)
        _until(lambda: any(m["method"] == "Page.captureScreenshot" for m in fake.sent))
        handled = threading.Event()
        recorder._command("Browser.getVersion", then=lambda _answer: handled.set())
        assert handled.wait(5)
        before = len(fake.sent)
        fake.queue(
            {
                "held": True,
                "method": "Page.frameNavigated",
                "sessionId": "S1",
                "params": {
                    "frame": {"id": "T1", "url": "http://www.example.com/deals"}
                },
            }
        )
        sealed: list = []
        sealing = threading.Thread(
            target=lambda: sealed.append(
                browser_record.sealed_record(tmp_path / "w0-record.json", timeout=5)
            )
        )
        sealing.start()
        # The seal is asked for, and the recorder sends its first command for it, while the navigation is held.
        _until(lambda: len(fake.sent) > before)
        assert len(fake.sent) > before
        fake.gate.set()
        sealing.join(10)
    finally:
        recorder.close()
    [body] = sealed
    assert [(one["when"], one["url"]) for one in body["screenshots"]] == [
        ("load", "http://shop.test/cart")
    ]


def test_a_new_record_starts_with_no_screenshots_of_the_last_trial(
    tmp_path, devtools_port
) -> None:
    fake, recorder = _recording(tmp_path, devtools_port)
    try:
        for message in _loaded("http://shop.test/"):
            fake.queue(message)
        browser_record.sealed_record(tmp_path / "w0-record.json", timeout=5)
        recorder.attach(devtools_port)
        assert recorder.record.body()["screenshots"] == []
        assert not any((tmp_path / "w0-shots").iterdir())
    finally:
        recorder.close()


# The trial's blocked list: the proxy's refusals, split by the record


def test_the_browser_s_refusals_are_split_into_pages_tried_and_requests_counted() -> (
    None
):
    proxy = [
        {"host": "www.example.com", "method": "GET", "via": "browser", "count": 3},
        {"host": "tracker.example.net", "method": "GET", "via": "browser", "count": 2},
        {"host": "api.example.org", "method": "POST", "tool": "pay", "count": 1},
    ]
    record = {
        "blocked_navigations": [
            {"url": "http://www.example.com/deals", "at": 1.0, "tab": 1}
        ],
        "blocked_page_requests": [{"host": "tracker.example.net", "count": 1}],
    }
    # One row for each page tried, without a copy of its address: the address is in the record.
    assert browser_record.split_blocked(proxy, record) == [
        # The agent's own calls are untouched.
        {"host": "api.example.org", "method": "POST", "tool": "pay", "count": 1},
        {
            "host": "www.example.com",
            "via": "browser",
            "what": "navigation",
            "at": 1.0,
        },
        {
            "host": "tracker.example.net",
            "via": "browser",
            "what": "page_request",
            "count": 1,
        },
    ]


def test_a_refusal_the_record_never_saw_stays_as_the_proxy_counted_it() -> None:
    # A worker's request, a tab watched late, or a name that resolved to loopback: the proxy is the record of refusal.
    proxy = [{"host": "localhost", "method": "GET", "via": "browser", "count": 1}]
    record = {"blocked_navigations": [], "blocked_page_requests": []}
    assert browser_record.split_blocked(proxy, record) == proxy


def test_with_no_record_the_proxy_s_counts_stand() -> None:
    proxy = [{"host": "www.example.com", "method": "GET", "via": "browser", "count": 3}]
    assert browser_record.split_blocked(proxy, None) == proxy


# What the trial keeps of its browser


def _runtime(metadata):
    from fi.alk.harness.process_runtime import EnvironmentRuntime, RuntimeState

    return EnvironmentRuntime(
        runtime_id="r",
        world_index=0,
        bundle_digest="d",
        state=RuntimeState.READY,
        metadata=metadata,
    )


def _started(
    tmp_path, attached: int, record: dict | None = None, *, requested: bool = False
):
    state = tmp_path / "w0.json"
    state.write_text(json.dumps({"attached": attached, "requested": requested}))
    record_path = tmp_path / "w0-record.json"
    if record is not None:
        record_path.write_text(json.dumps(record))
    return _runtime(
        {
            "browser": {
                "state": "started",
                "state_path": str(state),
                "record_path": str(record_path),
            }
        }
    )


def test_a_browser_nobody_attached_to_reads_not_used_never_an_empty_record(
    tmp_path,
) -> None:
    evidence = browser_record.browser_evidence(
        _started(tmp_path, 0, {"rows": []}), timeout=0.2
    )
    assert evidence == {"state": "not_used"}


def test_a_browser_asked_for_a_site_with_no_client_on_the_relay_was_used_as_its_notices_say(
    tmp_path,
) -> None:
    # The record and the trial's notices read one answer: a browser its proxy was asked through was used.
    from fi.alk.harness.kit_browser import browser_notices

    runtime = _started(tmp_path, 0, requested=True)
    assert browser_notices(runtime) == []
    evidence = browser_record.browser_evidence(runtime, timeout=0.2)
    assert evidence["state"] == "used"


def test_a_world_with_no_browser_has_no_browser_evidence(tmp_path) -> None:
    assert browser_record.browser_evidence(_runtime({}), timeout=0.2) is None
    assert browser_record.browser_evidence(
        _runtime({"browser": {"state": "not_started"}}), timeout=0.2
    ) == {"state": "not_started"}


def test_a_used_browser_s_record_is_sealed_and_kept(tmp_path) -> None:
    path = tmp_path / "w0-record.json"
    runtime = _started(tmp_path, 1)

    def answer():
        # The kit's client answers the seal the trial asks for.
        asked = browser_record.seal_request_path(path)
        for _ in range(100):
            if asked.exists():
                nonce = asked.read_text()
                path.write_text(
                    json.dumps(
                        {"complete": True, "rows": [{"kind": "click"}], "sealed": nonce}
                    )
                )
                return
            __import__("time").sleep(0.02)

    threading.Thread(target=answer, daemon=True).start()
    evidence = browser_record.browser_evidence(runtime, timeout=5)
    assert evidence == {"state": "used", "complete": True, "rows": [{"kind": "click"}]}


class _Uploads:
    def __init__(self, refuse: bool = False) -> None:
        self.refuse = refuse
        self.kinds: list = []

    async def upload_artifact(self, data, *, kind, scenario_key=None, deadline=None):
        self.kinds.append((kind, data))
        return None if self.refuse else f"artifact-{len(self.kinds)}"


def test_screenshots_are_uploaded_as_their_own_kind(tmp_path) -> None:
    import asyncio

    from fi.alk.harness.outbound import ArtifactKind

    shots = tmp_path / "w0-shots"
    shots.mkdir()
    (shots / "shot-001-load.jpg").write_bytes(b"\xff\xd8one")
    (shots / "shot-002-end.jpg").write_bytes(b"\xff\xd8two")
    evidence = {
        "state": "used",
        "screenshots": [
            {"file": "shot-001-load.jpg"},
            {"file": "shot-002-end.jpg"},
            {"file": "../escape.jpg"},
        ],
    }
    adapter = _Uploads()
    ids, notices = asyncio.run(
        browser_record.upload_screenshots(adapter, "one", evidence, shots)
    )
    assert ids == ("artifact-1", "artifact-2")
    assert [kind for kind, _ in adapter.kinds] == [ArtifactKind.SCREENSHOT] * 2
    # A row naming a file outside the folder is a screenshot not kept, and says so.
    assert notices == [browser_record.not_kept_notice(1)]


def test_a_listed_screenshot_that_cannot_be_sent_whole_and_as_named_is_said_not_kept(
    tmp_path, monkeypatch
) -> None:
    import asyncio
    import hashlib

    monkeypatch.setattr(browser_record, "SHOT_BYTES", 8)
    shots = tmp_path / "w0-shots"
    shots.mkdir()
    (shots / "shot-001-load.jpg").write_bytes(b"\xff\xd8one")
    (shots / "shot-002-load.jpg").write_bytes(b"\xff\xd8" + b"x" * 20)
    (shots / "shot-003-load.jpg").write_bytes(b"\xff\xd8two")
    evidence = {
        "state": "used",
        "screenshots": [
            {
                "file": "shot-001-load.jpg",
                "artifact_id": "sha256:" + hashlib.sha256(b"\xff\xd8one").hexdigest(),
            },
            # Larger than a screenshot may be: never sent cut.
            {"file": "shot-002-load.jpg"},
            # Not the bytes the row names.
            {"file": "shot-003-load.jpg", "artifact_id": "sha256:" + "0" * 64},
            # Listed, and gone from the folder.
            {"file": "shot-004-end.jpg"},
        ],
    }
    adapter = _Uploads()
    ids, notices = asyncio.run(
        browser_record.upload_screenshots(adapter, "one", evidence, shots)
    )
    assert ids == ("artifact-1",)
    assert [data for _, data in adapter.kinds] == [b"\xff\xd8one"]
    assert notices == [browser_record.not_kept_notice(3)]
    # Lost before they reached the platform: the notice never says the platform dropped them.
    assert "platform did not keep" not in notices[0]["message"]


def test_a_listed_screenshot_that_is_a_link_is_never_sent_even_to_the_right_bytes(
    tmp_path,
) -> None:
    import asyncio
    import hashlib

    shots = tmp_path / "w0-shots"
    shots.mkdir()
    real = tmp_path / "elsewhere.jpg"
    real.write_bytes(b"\xff\xd8one")
    (shots / "shot-001-load.jpg").symlink_to(real)
    evidence = {
        "state": "used",
        "screenshots": [
            {
                "file": "shot-001-load.jpg",
                "artifact_id": "sha256:" + hashlib.sha256(b"\xff\xd8one").hexdigest(),
            }
        ],
    }
    adapter = _Uploads()
    ids, notices = asyncio.run(
        browser_record.upload_screenshots(adapter, "one", evidence, shots)
    )
    assert ids == () and adapter.kinds == []
    assert notices == [browser_record.not_kept_notice(1)]


def test_a_listed_screenshot_that_is_not_a_plain_file_is_never_sent_and_never_waited_on(
    tmp_path,
) -> None:
    import asyncio
    import os
    import threading

    shots = tmp_path / "w0-shots"
    shots.mkdir()
    os.mkfifo(shots / "shot-001-load.jpg")
    evidence = {"state": "used", "screenshots": [{"file": "shot-001-load.jpg"}]}
    adapter = _Uploads()
    done: list[tuple] = []
    worker = threading.Thread(
        target=lambda: done.append(
            asyncio.run(
                browser_record.upload_screenshots(adapter, "one", evidence, shots)
            )
        ),
        daemon=True,
    )
    worker.start()
    worker.join(5)
    assert done, "reading a pipe listed as a screenshot waited for a writer"
    [(ids, notices)] = done
    assert ids == () and adapter.kinds == []
    assert notices == [browser_record.not_kept_notice(1)]


def test_screenshots_the_platform_did_not_keep_are_said_and_never_fail_the_trial(
    tmp_path,
) -> None:
    import asyncio

    shots = tmp_path / "w0-shots"
    shots.mkdir()
    (shots / "shot-001-end.jpg").write_bytes(b"\xff\xd8")
    evidence = {
        "state": "used",
        "screenshots": [{"file": "shot-001-end.jpg"}],
        "screenshots_capped": True,
    }
    ids, notices = asyncio.run(
        browser_record.upload_screenshots(_Uploads(refuse=True), "one", evidence, shots)
    )
    assert ids == ()
    assert [one["code"] for one in notices] == [
        "screenshots_capped",
        "screenshots_not_kept",
    ]


def test_screenshots_the_run_s_level_keeps_none_of_are_not_sent_and_say_the_level(
    tmp_path,
) -> None:
    import asyncio

    class NoShots(_Uploads):
        def keeps_artifact(self, kind) -> bool:
            return False

    shots = tmp_path / "w0-shots"
    shots.mkdir()
    (shots / "shot-001-load.jpg").write_bytes(b"\xff\xd8one")
    (shots / "shot-002-end.jpg").write_bytes(b"\xff\xd8two")
    evidence = {
        "state": "used",
        "screenshots": [{"file": "shot-001-load.jpg"}, {"file": "shot-002-end.jpg"}],
        "screenshots_capped": True,
    }
    adapter = NoShots()
    ids, notices = asyncio.run(
        browser_record.upload_screenshots(adapter, "one", evidence, shots)
    )
    assert ids == () and adapter.kinds == []
    assert notices == [browser_record.level_keeps_no_screenshots_notice(2)]
    assert (
        "level" in notices[0]["message"] and "not stored" not in notices[0]["message"]
    )


def test_a_new_trial_s_record_never_shows_the_last_trial_s_rows(
    tmp_path, devtools_port
) -> None:
    fake, recorder = _recording(tmp_path, devtools_port)
    try:
        for message in _loaded("http://shop.test/old"):
            fake.queue(message)
        assert browser_record.sealed_record(tmp_path / "w0-record.json", timeout=5)[
            "rows"
        ]
        recorder.attach(devtools_port)
        # Read from the file, as the trial reads it, before any seal is answered.
        on_disk = json.loads((tmp_path / "w0-record.json").read_text())
        assert on_disk["rows"] == [] and on_disk["screenshots"] == []
    finally:
        recorder.close()


def test_an_end_screenshot_the_browser_never_answers_does_not_hold_the_seal(
    tmp_path, devtools_port
) -> None:
    class _Silent(_FakeCdp):
        def send(self, message: dict) -> None:
            if message["method"] == "Page.captureScreenshot":
                with self.ready:
                    self.sent.append(message)
                return
            super().send(message)

    fake = _Silent()
    recorder = browser_record.BrowserRecorder(
        ["shop.test"],
        tmp_path / "w0-record.json",
        connect=lambda url: fake,
        shot_seconds=0.3,
    )
    recorder.attach(devtools_port)
    try:
        fake.queue(_attached())
        fake.queue(
            {
                "method": "Page.frameNavigated",
                "sessionId": "S1",
                "params": {"frame": {"id": "T1", "url": "http://shop.test/"}},
            }
        )
        body = browser_record.sealed_record(tmp_path / "w0-record.json", timeout=3)
    finally:
        recorder.close()
    assert body["complete"] is True
    assert [row["url"] for row in body["rows"]] == ["http://shop.test/"]


# A world with no door: the world_state file that says what it holds (the kit-owned file of refusals is tested in
# test_browser_blocked_log.py)


def test_the_sealed_record_carries_counts_never_rows() -> None:
    evidence = {
        "state": "used",
        "complete": True,
        "rows": [{"kind": "click"}, {"kind": "typing", "text": "red"}],
        "blocked_navigations": [{"url": "http://www.example.com/"}],
        "blocked_page_requests": [{"host": "t.example.net", "count": 4}],
        "screenshots": [{"file": "shot-001-end.jpg"}],
        "blocked": [{"host": "www.example.com"}],
    }
    assert browser_record.browser_counts(evidence) == {
        "state": "used",
        "complete": True,
        "rows": 2,
        "blocked_navigations": 1,
        "blocked_page_requests": 4,
        "screenshots": 1,
    }
    assert browser_record.browser_counts({"state": "not_used"}) == {"state": "not_used"}


def test_the_file_for_a_world_with_no_door_says_its_world_was_not_recorded(
    tmp_path,
) -> None:
    import asyncio

    adapter = _Uploads()
    stored = asyncio.run(
        browser_record.upload_browser_state(
            adapter,
            "one",
            {"state": "used", "rows": [{"kind": "click"}]},
            [{"host": "x.example.com", "count": 1}],
        )
    )
    [(kind, data)] = adapter.kinds
    body = json.loads(data)
    assert stored == "artifact-1" and kind.value == "world_state"
    assert body["schema"] != "futureagi.world-state.v1"
    assert body["recorded"] is False and body["why"] == "no_world_door"
    # Absent, never empty: no tables and no action log stand in for a world that was not read.
    assert "tables" not in body and "action_log" not in body
    assert body["browser"]["rows"] == [{"kind": "click"}]
    assert body["blocked"] == [{"host": "x.example.com", "count": 1}]


def test_a_blocked_list_that_could_not_be_read_is_said_to_be_unreadable(
    tmp_path,
) -> None:
    import asyncio

    adapter = _Uploads()
    asyncio.run(
        browser_record.upload_browser_state(adapter, "one", {"state": "used"}, None)
    )
    body = json.loads(adapter.kinds[0][1])
    assert body["blocked_unreadable"] is True and "blocked" not in body


def test_the_sealed_record_holds_the_browser_s_refusals_split_and_counted_never_their_addresses() -> (
    None
):
    proxy = {"host": "www.example.com", "method": "GET", "via": "browser", "count": 5}
    own = {"host": "api.other.test", "method": "POST", "tool": "lookup", "count": 1}
    changes = [
        {"who": "agent", "attempted": 0, "blocked": [proxy, own]},
        {"who": "pat", "attempted": 1, "blocked": []},
    ]
    record = {
        "blocked_navigations": [
            {"url": "http://www.example.com/deals?id=1", "at": 1.0},
            {"url": "http://www.example.com/cart", "at": 2.0},
        ],
        "blocked_page_requests": [{"host": "www.example.com", "count": 3}],
    }
    sealed = browser_record.sealed_browser_blocked(changes, record)
    assert sealed[0]["blocked"] == [
        own,
        {"host": "www.example.com", "via": "browser", "what": "navigation", "count": 2},
        {
            "host": "www.example.com",
            "via": "browser",
            "what": "page_request",
            "count": 3,
        },
    ]
    assert sealed[1] == changes[1]
    # The addresses stay in the world_state file; the input is left as it was.
    assert "url" not in json.dumps(sealed) and changes[0]["blocked"] == [proxy, own]


def test_with_no_record_the_sealed_record_keeps_the_proxy_s_counts() -> None:
    changes = [
        {
            "who": "agent",
            "blocked": [
                {"host": "a.test", "method": "GET", "via": "browser", "count": 2}
            ],
        }
    ]
    assert browser_record.sealed_browser_blocked(changes, None) == changes


def test_refusals_that_could_not_be_read_leave_the_sealed_record_saying_so_never_a_shorter_list() -> (
    None
):
    # The one source of the browser's refusals could not be read: the agent's sealed list keeps its own calls' rows,
    # holds none of the browser's in their place, and says the browser's are unreadable.
    door_row = {
        "host": "www.example.com",
        "method": "GET",
        "via": "browser",
        "count": 1,
    }
    own = {"host": "api.other.test", "method": "POST", "tool": "lookup", "count": 1}
    changes = [{"who": "agent", "attempted": 1, "blocked": [door_row, own]}]
    record = {"blocked_navigations": [{"url": "http://www.example.com/", "at": 1.0}]}
    [agent] = browser_record.sealed_browser_blocked(changes, record, refused=None)
    assert agent["browser_blocked_unreadable"] is True
    assert agent["blocked"] == [own]
    # Given nothing about the browser's own source, the entry's list is split as before and says nothing more.
    [plain] = browser_record.sealed_browser_blocked(changes, record)
    assert "browser_blocked_unreadable" not in plain


def test_a_capped_refusal_list_leaves_the_sealed_record_saying_it_was_capped() -> None:
    changes = [{"who": "agent", "attempted": 0}]
    refused = [
        {"host": "a.example.com", "method": "GET", "via": "browser", "count": 1},
        {"truncated": True},
    ]
    [agent] = browser_record.sealed_browser_blocked(
        changes, {"blocked_navigations": []}, refused=refused
    )
    assert agent["browser_blocked_truncated"] is True
    assert all("host" in one for one in agent["blocked"])
    assert [one["host"] for one in agent["blocked"]] == ["a.example.com"]


def test_the_listener_counts_every_autofill_name_the_spec_gives_a_secret() -> None:
    # The listener's secret names are the kit's list: each of the spec's eight is in it, and in the page's script.
    spec = {
        "current-password",
        "new-password",
        "one-time-code",
        "cc-number",
        "cc-csc",
        "cc-exp",
        "cc-exp-month",
        "cc-exp-year",
    }
    assert spec <= browser_record.SECRET_AUTOFILL
    listener = browser_record.listener_for("bexample")
    for token in spec:
        assert f'"{token}"' in listener


# Typed text and the run's artifact level


def _typed_evidence() -> dict:
    return {
        "state": "used",
        "rows": [
            {
                "kind": "click",
                "url": "http://shop.test/",
                "target": {"tag": "button", "text": "Buy"},
            },
            {
                "kind": "typing",
                "url": "http://shop.test/",
                "target": {"label": "Search"},
                "secret": False,
                "text": "red shoes",
            },
            {
                "kind": "typing",
                "url": "http://shop.test/",
                "target": {"label": "password"},
                "secret": True,
                "text": None,
            },
        ],
    }


def test_typed_text_leaves_with_a_run_whose_level_keeps_recordings() -> None:
    from fi.alk.harness.chat_worker import _ArtifactCollector

    body = browser_record.browser_file_body(
        _typed_evidence(), [], adapter=_ArtifactCollector(screenshots_kept=True)
    )
    assert [row.get("text") for row in body["browser"]["rows"]] == [
        None,
        "red shoes",
        None,
    ]
    assert "typed_text" not in body["browser"]


def test_typed_text_leaves_with_the_trace_at_a_level_that_keeps_no_recordings() -> None:
    import asyncio

    from fi.alk.harness.chat_worker import _ArtifactCollector

    # What the agent typed is the evidence of what it did, so it goes wherever the world_state file goes; secret
    # fields were never kept as text, at any level.
    adapter = _ArtifactCollector(screenshots_kept=False)
    body = browser_record.browser_file_body(_typed_evidence(), [], adapter=adapter)
    assert [row.get("text") for row in body["browser"]["rows"]] == [
        None,
        "red shoes",
        None,
    ]
    assert "typed_text" not in body["browser"]

    asyncio.run(
        browser_record.upload_browser_state(adapter, "one", _typed_evidence(), [])
    )
    stored = json.loads(base64.b64decode(adapter.artifacts[0]["data"]))
    assert [row.get("text") for row in stored["browser"]["rows"]] == [
        None,
        "red shoes",
        None,
    ]
    assert "typed_text" not in stored["browser"]


def test_the_one_setting_holds_typed_text_to_recordings_and_says_so(
    monkeypatch,
) -> None:
    import asyncio

    from fi.alk.harness.chat_worker import _ArtifactCollector

    monkeypatch.setattr(browser_record, "TYPED_TEXT_NEEDS_RECORDINGS", True)
    adapter = _ArtifactCollector(screenshots_kept=False)
    evidence = _typed_evidence()
    body = browser_record.browser_file_body(evidence, [], adapter=adapter)
    rows = body["browser"]["rows"]
    # That typing happened, and where, is kept; what was typed is not, and the file says why rather than reading as
    # nothing typed.
    assert [(row["kind"], row.get("text")) for row in rows] == [
        ("click", None),
        ("typing", None),
        ("typing", None),
    ]
    assert rows[1]["target"] == {"label": "Search"} and rows[1]["secret"] is False
    assert body["browser"]["typed_text"] == browser_record.TYPED_TEXT_NOT_KEPT_AT_LEVEL
    assert "red shoes" not in json.dumps(body)
    # The record the trial read is left as it was.
    assert evidence["rows"][1]["text"] == "red shoes"

    asyncio.run(
        browser_record.upload_browser_state(adapter, "one", _typed_evidence(), [])
    )
    stored = json.loads(base64.b64decode(adapter.artifacts[0]["data"]))
    assert "red shoes" not in json.dumps(stored)
    assert (
        stored["browser"]["typed_text"] == browser_record.TYPED_TEXT_NOT_KEPT_AT_LEVEL
    )


def test_ci_runs_each_client_s_journey_in_a_row_of_its_own_and_fails_if_it_skips() -> (
    None
):
    """Playwright, Puppeteer and browser-use each get a row, so one client's install cannot fail another's; every
    test of the clients file is chosen by some row, and a skip fails it."""
    root = Path(__file__).resolve().parents[2]
    jobs = yaml.safe_load(
        (root / ".github" / "workflows" / "sdk-smoke.yml").read_text(encoding="utf-8")
    )["jobs"]
    (job,) = [
        one
        for one in jobs.values()
        if "tests/harness/test_kit_browser_clients.py" in json.dumps(one)
    ]
    assert job["strategy"]["fail-fast"] is False
    assert set(job["strategy"]["matrix"]["client"]) == {
        "playwright",
        "puppeteer",
        "browser_use",
    }
    steps = "\n".join(str(step.get("run", "")) for step in job["steps"])
    assert '! grep -q "skipped"' in steps
    assert "--before=" in steps and "--exclude-newer" in steps
    tests = (root / "tests" / "harness" / "test_kit_browser_clients.py").read_text(
        encoding="utf-8"
    )
    names = [
        line.split("(")[0].removeprefix("def ")
        for line in tests.splitlines()
        if line.startswith("def test_")
    ]
    chosen = ("playwright", "plain_devtools", "puppeteer", "browser_use")
    assert names and all(any(word in name for word in chosen) for name in names), names


def test_a_script_move_after_the_agent_acted_on_the_page_is_the_agent_s_until_the_next_page(
    tmp_path,
) -> None:
    """The browser's input mark lapses after a few seconds and a window opened uses it up; a move a page's script makes
    after the agent clicked or typed on that page is still the agent's. On a new page with no input, it is the page's."""
    recorder = browser_record.BrowserRecorder(
        ["shop.test"], tmp_path / "w0-record.json", connect=_refuse_connect
    )
    recorder._tabs = {"s1": ("1", "main")}

    def asked(url: str) -> None:
        recorder.handle(
            {
                "method": "Network.requestWillBeSent",
                "sessionId": "s1",
                "params": {
                    "request": {"url": url},
                    "type": "Document",
                    "frameId": "main",
                    "initiator": {"type": "script"},
                    "hasUserGesture": False,
                },
            }
        )

    def page(url: str) -> None:
        recorder.handle(
            {
                "method": "Page.frameNavigated",
                "sessionId": "s1",
                "params": {"frame": {"id": "main", "url": url}},
            }
        )

    page("http://shop.test/pay")
    recorder.handle(
        {
            "method": "Runtime.bindingCalled",
            "sessionId": "s1",
            "params": {
                "name": recorder.binding,
                "payload": json.dumps(
                    {
                        "kind": "click",
                        "url": "http://shop.test/pay",
                        "target": {"tag": "button", "text": "Pay"},
                    }
                ),
            },
        }
    )
    asked("http://late.example/x")
    page("http://shop.test/next")
    asked("http://timer.example/x")

    body = recorder.record.body()
    assert [one["url"] for one in body["blocked_navigations"]] == [
        "http://late.example/x"
    ]
    assert {one["host"] for one in body["blocked_page_requests"]} == {"timer.example"}


def test_a_page_s_refresh_to_an_address_with_a_fragment_is_its_own_request(
    tmp_path,
) -> None:
    # The browser names the refresh's address with its fragment, and the request it then makes without it.
    recorder = browser_record.BrowserRecorder(
        ["shop.test"], tmp_path / "w0-record.json", connect=_refuse_connect
    )
    recorder._tabs = {"s1": ("1", "main")}
    recorder.handle(
        {
            "method": "Page.frameRequestedNavigation",
            "sessionId": "s1",
            "params": {
                "frameId": "main",
                "reason": "metaTagRefresh",
                "url": "http://meta.example/x#part",
                "disposition": "currentTab",
            },
        }
    )
    recorder.handle(
        {
            "method": "Network.requestWillBeSent",
            "sessionId": "s1",
            "params": {
                "request": {"url": "http://meta.example/x", "urlFragment": "#part"},
                "type": "Document",
                "frameId": "main",
                "initiator": {"type": "other"},
            },
        }
    )
    body = recorder.record.body()
    assert body["blocked_navigations"] == []
    assert {one["host"] for one in body["blocked_page_requests"]} == {"meta.example"}


def _tabbed(tmp_path, *tabs: tuple[str, str, str | None]):
    """A recorder told of each tab, as the browser tells it: (session, tab, the tab that opened it)."""
    recorder = browser_record.BrowserRecorder(
        ["shop.test"], tmp_path / "w0-record.json", connect=_refuse_connect
    )
    for session, tab, opener in tabs:
        info = {"type": "page", "targetId": tab}
        if opener:
            info["openerId"] = opener
        recorder.handle(
            {
                "method": "Target.attachedToTarget",
                "params": {"sessionId": session, "targetInfo": info},
            }
        )
    return recorder


def _page_moves(recorder, session: str, url: str, **extra) -> None:
    recorder.handle(
        {
            "method": "Network.requestWillBeSent",
            "sessionId": session,
            "params": {
                "request": {"url": url},
                "type": "Document",
                "frameId": recorder._tabs[session][1],
                "initiator": {"type": "script"},
                "hasUserGesture": False,
                **extra,
            },
        }
    )


def _listener_says(recorder, session: str, row: dict) -> None:
    recorder.handle(
        {
            "method": "Runtime.bindingCalled",
            "sessionId": session,
            "params": {"name": recorder.binding, "payload": json.dumps(row)},
        }
    )


_CLICK = {"kind": "click", "url": "http://shop.test/pay", "target": {"tag": "button"}}


def test_a_window_and_the_tab_that_opened_it_are_one_for_the_agent_s_input(
    tmp_path,
) -> None:
    """The agent clicked in the opener, and the window it opened moved; the agent clicked in a window, and the tab
    that opened it moved: both the agent's. A tab outside that family is not marked by them."""
    recorder = _tabbed(
        tmp_path,
        ("s1", "opener", None),
        ("s2", "window", "opener"),
        ("s3", "other", None),
        ("s4", "second", None),
        ("s5", "second-window", "second"),
    )
    _listener_says(recorder, "s1", _CLICK)
    _page_moves(recorder, "s2", "http://window.example/x")
    _page_moves(recorder, "s3", "http://unrelated.example/x")
    _listener_says(recorder, "s5", _CLICK)
    _page_moves(recorder, "s4", "http://opener.example/x")

    body = recorder.record.body()
    assert [one["url"] for one in body["blocked_navigations"]] == [
        "http://window.example/x",
        "http://opener.example/x",
    ]
    assert {one["host"] for one in body["blocked_page_requests"]} == {
        "unrelated.example"
    }


def test_a_mark_from_the_listener_makes_the_page_s_moves_the_agent_s_and_leaves_no_row(
    tmp_path,
) -> None:
    """A key, a press or a menu the browser was given is sent as a mark with nothing of what it was."""
    recorder = _tabbed(tmp_path, ("s1", "tab", None))
    _listener_says(recorder, "s1", {"kind": "mark"})
    _page_moves(recorder, "s1", "http://keyed.example/x")

    body = recorder.record.body()
    assert [one["url"] for one in body["blocked_navigations"]] == [
        "http://keyed.example/x"
    ]
    assert body["rows"] == []


def test_each_move_filed_as_the_agent_s_names_its_basis_and_says_it_is_a_guess(
    tmp_path,
) -> None:
    recorder = _tabbed(tmp_path, ("s1", "tab", None))
    _page_moves(recorder, "s1", "http://marked.example/x", hasUserGesture=True)
    _page_moves(recorder, "s1", "http://typed.example/x", initiator={"type": "other"})
    _listener_says(recorder, "s1", _CLICK)
    _page_moves(recorder, "s1", "http://after.example/x")

    body = recorder.record.body()
    assert [
        (one["url"], one["basis"], one["guess"]) for one in body["blocked_navigations"]
    ] == [
        ("http://marked.example/x", "input_mark", True),
        ("http://typed.example/x", "no_page_script", True),
        ("http://after.example/x", "input_on_page", True),
    ]


def test_a_page_s_refresh_to_an_address_with_an_empty_query_and_a_fragment_is_its_own_request(
    tmp_path,
) -> None:
    # The browser keeps the empty "?" in the request it makes; only the fragment is cut.
    recorder = _tabbed(tmp_path, ("s1", "tab", None))
    recorder.handle(
        {
            "method": "Page.frameRequestedNavigation",
            "sessionId": "s1",
            "params": {
                "frameId": "tab",
                "reason": "metaTagRefresh",
                "url": "http://meta.example/x?#part",
                "disposition": "currentTab",
            },
        }
    )
    _page_moves(recorder, "s1", "http://meta.example/x?", initiator={"type": "other"})

    body = recorder.record.body()
    assert body["blocked_navigations"] == []
    assert {one["host"] for one in body["blocked_page_requests"]} == {"meta.example"}


def test_who_asked_for_a_page_off_the_list_is_read_from_the_browser_s_own_events(
    tmp_path,
) -> None:
    """A click the agent made counts as its attempt even where the page's handler moves the page; a page's own timer,
    a redirect and a refresh count as the page's requests."""
    recorder = browser_record.BrowserRecorder(
        ["shop.test"], tmp_path / "w0-record.json", connect=_refuse_connect
    )
    recorder._tabs = {"s1": ("1", "main")}

    def asked(url: str, **extra) -> None:
        recorder.handle(
            {
                "method": "Network.requestWillBeSent",
                "sessionId": "s1",
                "params": {
                    "request": {"url": url},
                    "type": "Document",
                    "frameId": "main",
                    **extra,
                },
            }
        )

    asked("http://clicked.example/x", initiator={"type": "script"}, hasUserGesture=True)
    asked("http://timer.example/x", initiator={"type": "script"}, hasUserGesture=False)
    asked(
        "http://redirected.example/x",
        initiator={"type": "other"},
        redirectResponse={"status": 302},
    )
    for reason, url in (
        ("metaTagRefresh", "http://meta.example/x"),
        ("httpHeaderRefresh", "http://header.example/x"),
    ):
        recorder.handle(
            {
                "method": "Page.frameRequestedNavigation",
                "sessionId": "s1",
                "params": {
                    "frameId": "main",
                    "reason": reason,
                    "url": url,
                    "disposition": "currentTab",
                },
            }
        )
        asked(url, initiator={"type": "other"})
    asked("http://typed.example/x", initiator={"type": "other"})

    body = recorder.record.body()
    assert [one["url"] for one in body["blocked_navigations"]] == [
        "http://clicked.example/x",
        "http://typed.example/x",
    ]
    assert {one["host"] for one in body["blocked_page_requests"]} == {
        "timer.example",
        "redirected.example",
        "meta.example",
        "header.example",
    }


# The browser's own file: one writer, what it says of the world's tables, and its bound


@pytest.mark.parametrize(
    ("why", "said"),
    [
        (
            "no_world_door",
            {"recorded": False, "not_held": ["tables", "action_log"]},
        ),
        # A door stood: the world was recorded, but its end could not be read, and its log is no part of this file.
        ("world_end_unreadable", {"not_held": ["tables", "action_log"]}),
        # The world's end was read: its tables and its log are in the end state, never said to be missing.
        ("world_end_in_end_state", {"in_end_state": ["tables", "action_log"]}),
    ],
)
def test_the_browser_s_file_says_where_the_world_s_records_are_for_each_why(
    why, said
) -> None:
    import asyncio

    adapter = _Uploads()
    asyncio.run(
        browser_record.upload_browser_state(
            adapter, "one", {"state": "used", "rows": []}, [], why=why
        )
    )
    body = json.loads(adapter.kinds[0][1])
    assert body["schema"] == browser_record.BROWSER_STATE_SCHEMA
    assert body["why"] == why
    assert {
        key: body[key]
        for key in ("recorded", "not_held", "in_end_state")
        if key in body
    } == said
    # No tables and no action log, in any case: the file holds the browser's record only.
    assert "tables" not in body and "action_log" not in body


def test_the_browser_s_file_takes_its_why_from_a_fixed_list_and_no_action_log() -> None:
    import asyncio

    assert browser_record.BROWSER_STATE_WHYS == (
        "no_world_door",
        "world_end_unreadable",
        "world_end_in_end_state",
    )
    with pytest.raises(ValueError):
        asyncio.run(
            browser_record.upload_browser_state(
                _Uploads(), "one", {"state": "used"}, [], why="something_else"
            )
        )
    with pytest.raises(TypeError):
        asyncio.run(
            browser_record.upload_browser_state(
                _Uploads(),
                "one",
                {"state": "used"},
                [],
                why="world_end_unreadable",
                action_log=[],
            )
        )


def test_the_browser_file_s_shares_and_its_fixed_part_add_up_to_no_more_than_its_bound() -> (
    None
):
    shares = browser_record.BROWSER_FILE_SHARES
    assert set(shares) == {
        "rows",
        "blocked_navigations",
        "blocked_page_requests",
        "screenshots",
        "blocked",
    }
    assert browser_record.BROWSER_FILE_BYTES == 4 * 1024 * 1024
    assert (
        sum(shares.values()) + browser_record.BROWSER_FILE_FIXED_BYTES
        <= browser_record.BROWSER_FILE_BYTES
    )


# Other calls the world refused in one trial, beside the browser's own, for the fullest file.
_OTHER_REFUSALS = 200


def _fullest(char: str) -> tuple[dict, list[dict]]:
    """The fullest record and blocked list the kit can keep for one trial at its caps, every string at its limit and
    made of ``char``."""
    import itertools

    ticks = itertools.count()
    record = BrowserRecord(["shop.test"], clock=lambda: float(next(ticks)))

    def host(i: int) -> str:
        # A host of 253 characters, one per ``i``.
        return f"h{i}." + char * (253 - len(f"h{i}.") - len(".test")) + ".test"

    for i in range(browser_record.RECORD_ROWS):
        record.acted(
            f"tab-{i % 7}",
            json.dumps(
                {
                    "kind": "typing",
                    "url": f"http://shop.test/{i}/" + char * 2100,
                    "target": {
                        key: f"{i}{key}" + char * 100
                        for key in browser_record._TARGET_FIELDS
                    },
                    "text": f"{i}" + char * 300,
                }
            ),
        )
    for i in range(browser_record.RECORD_ROWS):
        record.requested(
            f"tab-{i}",
            f"http://{host(i)}/" + char * 2100,
            document=True,
            main_frame=True,
            # The longest basis an attempt can name.
            basis="no_page_script",
        )
    for i in range(browser_record.RECORD_ROWS):
        record.requested(
            "tab-x",
            f"http://{host(10_000 + i)}" + char * 100 + "/x",
            document=False,
            main_frame=False,
        )
    for i in range(browser_record.SHOTS):
        record.photographed(
            "tab-1",
            when="page",
            url="http://shop.test/" + char * 2100,
            file=f"shot-{i:03d}.jpg",
            size=1,
            artifact_id="sha256:" + "0" * 64,
        )
    record.broken(char * 300)
    evidence = {"state": "used", **record.body()}
    blocked = [
        {
            "host": host(20_000 + i) + char * 50,
            "method": char * 100,
            "tool": char * 100,
            "via": char * 100,
            "count": 1,
        }
        for i in range(_OTHER_REFUSALS)
    ]
    blocked += [
        {"host": one["host"], "method": "GET", "via": "browser", "count": 1}
        for one in evidence["blocked_page_requests"]
    ]
    return evidence, blocked


def _stored(evidence: dict, blocked: list[dict] | None) -> bytes:
    """The browser's file as the platform stores it: written by the kit, then masked as the upload masks it."""
    import asyncio

    from fi.alk.harness.artifact_masking import mask_artifact
    from fi.alk.harness.outbound import ArtifactKind

    adapter = _Uploads()
    asyncio.run(
        browser_record.upload_browser_state(
            adapter, "one", evidence, blocked, why="world_end_unreadable"
        )
    )
    [(kind, data)] = adapter.kinds
    assert kind is ArtifactKind.WORLD_STATE
    return mask_artifact(data, kind)


def test_the_fullest_plain_record_the_kit_keeps_today_is_stored_whole() -> None:
    evidence, blocked = _fullest("a")
    assert (
        len(evidence["rows"]),
        len(evidence["blocked_navigations"]),
        len(evidence["blocked_page_requests"]),
        len(evidence["screenshots"]),
    ) == (
        browser_record.RECORD_ROWS,
        browser_record.RECORD_ROWS,
        browser_record.RECORD_ROWS,
        browser_record.SHOTS,
    )
    data = _stored(evidence, blocked)
    body = json.loads(data)
    assert len(data) <= browser_record.BROWSER_FILE_BYTES
    # Nothing left out: the bound never quietly lowers the record's own caps.
    assert "left_out" not in body["browser"] and "blocked_left_out" not in body
    assert body["browser"]["truncated"] is False
    for key in ("rows", "blocked_navigations", "blocked_page_requests", "screenshots"):
        assert body["browser"][key] == evidence[key]
    assert len(body["blocked"]) == _OTHER_REFUSALS + 2 * browser_record.RECORD_ROWS
    assert not any(one.get("truncated") for one in body["blocked"])


@pytest.mark.parametrize(
    "char",
    [
        '"',
        "\u0001",
        # Half of a character above U+FFFF, as a page's listener can send it.
        "\ud83d",
        "\U0001f600",
    ],
    ids=["quote", "control", "lone_surrogate", "above_bmp"],
)
def test_the_stored_browser_file_stays_within_its_bound_whatever_its_characters(
    char,
) -> None:
    evidence, blocked = _fullest(char)
    data = _stored(evidence, blocked)
    assert len(data) <= browser_record.BROWSER_FILE_BYTES
    body = json.loads(data)
    left_out = body["browser"].get("left_out", {})
    # Each list keeps rows from its start and counts the rest; the record says it was cut.
    for key in ("rows", "blocked_navigations", "blocked_page_requests", "screenshots"):
        kept = body["browser"][key]
        assert kept == evidence[key][: len(kept)]
        assert len(kept) + left_out.get(key, 0) == len(evidence[key])
    assert left_out and body["browser"]["truncated"] is True
    rows = [one for one in body["blocked"] if "truncated" not in one]
    assert len(rows) + body.get("blocked_left_out", 0) == (
        _OTHER_REFUSALS + 2 * browser_record.RECORD_ROWS
    )


def test_a_list_past_its_share_keeps_its_first_rows_counts_the_rest_and_takes_no_room_from_another(
    monkeypatch,
) -> None:
    rows = [{"kind": "click", "url": f"http://shop.test/{i}"} for i in range(10)]
    one = len(json.dumps(rows[0], sort_keys=True)) + 2
    monkeypatch.setitem(browser_record.BROWSER_FILE_SHARES, "rows", 2 + 3 * one)
    evidence = {
        "state": "used",
        "complete": True,
        "truncated": False,
        "rows": rows,
        "blocked_navigations": [{"url": "http://www.example.com/", "at": 1.0}],
    }
    body = browser_record.browser_file_body(evidence, [], adapter=_Kept())
    assert body["browser"]["rows"] == rows[:3]
    assert body["browser"]["left_out"] == {"rows": 7}
    assert body["browser"]["truncated"] is True
    assert body["browser"]["blocked_navigations"] == evidence["blocked_navigations"]
    # What happened stays counted from the record, not from what was stored.
    assert browser_record.browser_counts(evidence)["rows"] == 10


def test_a_blocked_list_past_its_share_ends_with_the_mark_the_platform_reads(
    monkeypatch,
) -> None:
    blocked = [
        {"host": f"h{i}.example.com", "method": "GET", "count": 1} for i in range(10)
    ]
    one = len(json.dumps(blocked[0], sort_keys=True)) + 2
    mark = len(json.dumps({"truncated": True})) + 2
    monkeypatch.setitem(
        browser_record.BROWSER_FILE_SHARES, "blocked", 2 + 4 * one + mark
    )
    body = browser_record.browser_file_body({"state": "used"}, blocked, adapter=_Kept())
    assert body["blocked"] == [*blocked[:4], {"truncated": True}]
    assert body["blocked_left_out"] == 6
    # A list its source already capped keeps the mark, and counts nothing it never had.
    capped = browser_record.browser_file_body(
        {"state": "used"}, [blocked[0], {"truncated": True}], adapter=_Kept()
    )
    assert capped["blocked"] == [blocked[0], {"truncated": True}]
    assert "blocked_left_out" not in capped


def test_a_refused_page_request_s_host_is_kept_to_a_host_s_length() -> None:
    record, _ = _record()
    long = "a" * 300 + ".example.com"
    for url in (f"http://{long}/x", f"http://{long[:253]}zz.example.org/y"):
        record.requested("T1", url, document=False, main_frame=False)
    # Cut to 253, the two hosts share one place, and are counted together.
    assert record.body()["blocked_page_requests"] == [{"host": long[:253], "count": 2}]


def test_the_file_s_blocked_rows_keep_no_address_and_cut_their_strings() -> None:
    proxy = [
        {"host": "www.example.com", "method": "GET", "via": "browser", "count": 1},
        {
            "host": "b" * 300,
            "method": "M" * 100,
            "tool": "t" * 100,
            "via": "v" * 100,
            "count": 1,
        },
    ]
    record = {
        "blocked_navigations": [
            {"url": "http://www.example.com/deals?id=1", "at": 1.0, "tab": 1}
        ],
    }
    body = browser_record.browser_file_body(
        {"state": "used", **record}, proxy, adapter=_Kept()
    )
    assert body["blocked"] == [
        {
            "host": "b" * 253,
            "method": "M" * 80,
            "tool": "t" * 80,
            "via": "v" * 80,
            "count": 1,
        },
        # One row for each refused navigation, as before, without a copy of its address: that is in the record.
        {"host": "www.example.com", "via": "browser", "what": "navigation", "at": 1.0},
    ]
    assert body["browser"]["blocked_navigations"] == record["blocked_navigations"]


class _Kept:
    """A run whose level keeps the browser's typed text and screenshots."""

    def keeps_artifact(self, _kind) -> bool:
        return True
