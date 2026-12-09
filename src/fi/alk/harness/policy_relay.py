"""The relay between the agent under test and an outside trainer's model (RL path B).

The agent runs in the sandbox as in any hosted run; only its model lives outside. Its OpenAI-compatible client is
pointed at this relay (`environment()`), one per world, on loopback. Each call is forwarded unchanged to the trainer's
endpoint with the trainer's key and `X-FI-Episode-Id`, the call execution the scheduler is running in this world (read
from the world's call file on every request), so the trainer can pair each reward with the outputs that earned it. The
trainer's key lives only in this process: the agent holds a local token that is good for nothing but this relay.

A call made while no episode runs is refused, never forwarded unlabelled."""

from __future__ import annotations

import http.client
import json
import secrets
import threading
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

EPISODE_HEADER = "X-FI-Episode-Id"
ATTEMPT_HEADER = "X-FI-Attempt-Number"
CALL_SEQ_HEADER = "X-FI-Call-Seq"
# The agent's client calls `<base>/chat/completions` with a base that ends in `/v1`, as OpenAI's does; the trainer's
# base URL stands for that `/v1`.
_PREFIX = "/v1"
_PIECE = 65536
# Never forwarded: the hop to this relay, the agent's local token, a label the agent tried to set itself, and the
# body's framing, which is sent again for the body as read.
_DROPPED_REQUEST = frozenset(
    {
        "host",
        "authorization",
        EPISODE_HEADER.lower(),
        ATTEMPT_HEADER.lower(),
        CALL_SEQ_HEADER.lower(),
        "content-length",
        "transfer-encoding",
        "connection",
        "proxy-connection",
        "keep-alive",
        "te",
        "trailer",
        "upgrade",
        "proxy-authorization",
    }
)
# The answer is relayed until the trainer closes it, so its own framing is not.
_DROPPED_RESPONSE = frozenset({"content-length", "transfer-encoding", "connection", "keep-alive"})


class PolicyRelay:
    """One world's relay to the trainer, counting the calls it forwards for each episode."""

    def __init__(self, base_url: str, api_key: str, call_file: Path, *, timeout: float | None = None) -> None:
        target = urlsplit(base_url.rstrip("/"))
        if target.scheme not in {"http", "https"} or not target.hostname:
            raise ValueError("the policy endpoint must be an absolute http(s) URL")
        self._target = target
        self._api_key = api_key
        self._call_file = call_file
        self._timeout = timeout if timeout is not None else _call_seconds()
        self._token = secrets.token_hex(24)
        self._calls: Counter[tuple[str, int]] = Counter()
        self._sequences: Counter[tuple[str, int]] = Counter()
        self._lock = threading.Lock()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _handler(self))
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}{_PREFIX}"

    def environment(self) -> dict[str, str]:
        """The agent's model settings: the openai SDKs read `OPENAI_BASE_URL`, langchain and litellm
        `OPENAI_API_BASE`. The key is this relay's local token, never the trainer's."""
        return {"OPENAI_BASE_URL": self.url, "OPENAI_API_BASE": self.url, "OPENAI_API_KEY": self._token}

    def calls(self, episode: str, attempt: int | None = None) -> int:
        """How many calls this relay forwarded for `episode` (or a specific `attempt`)."""
        with self._lock:
            if attempt is not None:
                return self._calls[(episode, attempt)]
            return sum(count for (ep, _), count in self._calls.items() if ep == episode)

    def episode_attempt(self) -> tuple[str, int] | None:
        try:
            raw = self._call_file.read_text(encoding="utf-8")
        except OSError:
            return None
        lines = raw.splitlines()
        if not lines:
            return None
        episode = lines[0].strip()
        if not episode:
            return None
        if len(lines) >= 2 and lines[1].strip():
            try:
                attempt = int(lines[1].strip())
            except ValueError:
                return None
            if attempt < 1:
                return None
        else:
            attempt = 1
        return episode, attempt

    def episode(self) -> str | None:
        pair = self.episode_attempt()
        return pair[0] if pair is not None else None

    def next_sequence(self, episode: str, attempt: int = 1) -> int:
        with self._lock:
            self._sequences[(episode, attempt)] += 1
            return self._sequences[(episode, attempt)]

    def count(self, episode: str, attempt: int = 1) -> None:
        with self._lock:
            self._calls[(episode, attempt)] += 1

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def _call_seconds() -> float:
    """As long as the runner waits on one chat turn, since the agent's model call is inside it."""
    from .chat_call_runner import _chat_target_timeout_seconds

    return _chat_target_timeout_seconds()


def _handler(relay: PolicyRelay) -> type[BaseHTTPRequestHandler]:
    target = relay._target

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args: object) -> None:
            return

        def _forward(self) -> None:
            if not secrets.compare_digest(self.headers.get("authorization", ""), f"Bearer {relay._token}"):
                self._refuse(401, "invalid_token", "this relay takes only the token it was given")
                return
            path = self.path
            if path != _PREFIX and not path.startswith(_PREFIX + "/") and not path.startswith(_PREFIX + "?"):
                self._refuse(404, "not_found", f"the relay serves {_PREFIX}/...")
                return
            if self.headers.get("transfer-encoding"):
                self._refuse(411, "length_required", "send the request body with a content-length")
                return
            pair = relay.episode_attempt()
            if pair is None:
                self._refuse(409, "no_episode", "no episode is running in this world, so the call is not forwarded")
                return
            episode, attempt = pair
            seq = relay.next_sequence(episode, attempt)
            size = int(self.headers.get("content-length") or 0)
            body = self.rfile.read(size) if size else b""
            headers = {key: value for key, value in self.headers.items() if key.lower() not in _DROPPED_REQUEST}
            headers["Authorization"] = f"Bearer {relay._api_key}"
            headers[EPISODE_HEADER] = episode
            headers[ATTEMPT_HEADER] = str(attempt)
            headers[CALL_SEQ_HEADER] = str(seq)
            headers["Content-Length"] = str(len(body))
            connection_type = http.client.HTTPSConnection if target.scheme == "https" else http.client.HTTPConnection
            upstream = connection_type(target.hostname, target.port, timeout=relay._timeout)
            try:
                upstream.request(self.command, target.path + path[len(_PREFIX) :], body=body, headers=headers)
                answer = upstream.getresponse()
            except (OSError, http.client.HTTPException):
                upstream.close()
                self._refuse(502, "policy_unreachable", "the trainer's endpoint could not be reached")
                return
            relay.count(episode, attempt)  # the call reached the trainer, whatever it answered
            try:
                self.send_response(answer.status, answer.reason)
                for key, value in answer.getheaders():
                    if key.lower() not in _DROPPED_RESPONSE:
                        self.send_header(key, value)
                self.send_header("connection", "close")
                self.end_headers()
                # Piece by piece as the trainer sends them, so a streamed answer streams.
                while piece := answer.read1(_PIECE):
                    self.wfile.write(piece)
                    self.wfile.flush()
            except OSError:
                return
            finally:
                self.close_connection = True
                upstream.close()

        def _refuse(self, status: int, code: str, message: str) -> None:
            content = json.dumps({"error": {"message": message, "type": "policy_relay", "code": code}}).encode()
            self.send_response(status)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(content)))
            self.send_header("connection", "close")
            self.end_headers()
            self.wfile.write(content)
            self.close_connection = True

        # Model calls are POSTs; nothing else is forwarded with the trainer's key.
        do_POST = _forward  # noqa: N815 - BaseHTTPRequestHandler API

    return Handler


__all__ = ["ATTEMPT_HEADER", "CALL_SEQ_HEADER", "EPISODE_HEADER", "PolicyRelay"]
