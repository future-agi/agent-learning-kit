"""Tiny local echo agents, one per transport, for the transport and readiness tests.

Each agent keeps its own conversation memory the way a real agent does: the process agent (run
behind the command bridge) in its process, the WebSocket agent per socket, the SSE agent per conversation id. Asked to remember a
reference code it says "Noted."; asked what the code was, it answers from that memory only.
"""

from __future__ import annotations

import json
import re
import socket
import sys
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

END_MARKER = "<<END>>"
_CODE = re.compile(r"FAGI-[0-9A-F]+")

PROCESS_AGENT = r'''
import json, os, re, sys, time
mode = sys.argv[1] if len(sys.argv) > 1 else "marker"
memory = []
if mode in ("paced", "pacedframes"):
    # A slow start: the banner arrives after the first turn was written.
    time.sleep(0.5)
    print("agent ready", flush=True)
while True:
    line = sys.stdin.readline()
    if not line:
        break
    request = json.loads(line)
    text = request.get("text") or (request.get("new_message") or {}).get("content") or ""
    found = re.search(r"FAGI-[0-9A-F]+", text)
    if found:
        memory.append(found.group(0))
        reply = "Noted."
    elif "what was" in text.lower():
        reply = memory[-1] if memory else "I do not know."
    else:
        reply = "echo: " + text
    if mode == "hang" or (mode == "slow" and "slow" in text):
        time.sleep(60)
    elif mode == "paced":
        print("reply to %r" % text, flush=True)
        time.sleep(0.5)
        print("second line of reply to %r" % text)
        print("<<END>>")
    elif mode == "pacedframes":
        print(json.dumps({"type": "delta", "text": "reply to %r" % text}), flush=True)
        time.sleep(0.5)
        print(json.dumps({"type": "delta", "text": ", continued"}))
        print(json.dumps({"type": "done"}))
    elif mode == "overlong":
        if "long" in text:
            print("x" * (2 * 1024 * 1024))
        print(json.dumps({"content": reply, "pid": os.getpid()}))
        print("<<END>>")
    elif mode == "badframe":
        if "bad" in text:
            print(json.dumps({"type": "delta", "text": 7}))
            print(json.dumps({"type": "delta", "text": "left over"}))
        else:
            print(json.dumps({"type": "delta", "text": reply}))
        print(json.dumps({"type": "done"}))
    elif mode == "exit":
        sys.stderr.write("agent crashed\n")
        sys.exit(3)
    elif mode == "line":
        print(json.dumps({"content": reply, "pid": os.getpid()}))
    elif mode == "frames":
        for word in reply.split(" "):
            print(json.dumps({"type": "delta", "text": word + " "}))
        print(json.dumps({"type": "done"}))
    else:
        print(reply)
        print("pid=%d" % os.getpid())
        print("<<END>>")
    sys.stdout.flush()
'''

FRAME_SPEC = {
    "completion": {"path": "data.type", "values": ["done"]},
    "failure": {"path": "data.type", "values": ["error"]},
    "text": [
        {"mode": "delta", "path": "data.text", "when": {"path": "data.type", "values": ["delta"]}}
    ],
}


def write_process_agent(folder: Path) -> list[str]:
    script = folder / "process_agent.py"
    script.write_text(PROCESS_AGENT, encoding="utf-8")
    return [sys.executable, str(script)]


def _reply(memory: list[str], text: str) -> str:
    found = _CODE.search(text)
    if found:
        memory.append(found.group(0))
        return "Noted."
    if "what was" in text.lower():
        return memory[-1] if memory else "I do not know."
    return "echo: " + text


@contextmanager
def websocket_agent(*, silent: bool = False, forgetful: bool = False):
    """An agent speaking its own frames: {"type": "user", "text"} in; deltas, then done, out."""
    from websockets.sync.server import serve

    state = {"connections": 0, "requests": []}

    def handler(connection):
        state["connections"] += 1
        memory: list[str] = []
        session = f"session-{state['connections']}"
        for raw in connection:
            request = json.loads(raw)
            state["requests"].append(request)
            if silent:
                continue
            reply = _reply([] if forgetful else memory, str(request.get("text") or ""))
            connection.send(json.dumps({"type": "session", "id": session}))
            for word in reply.split(" "):
                connection.send(json.dumps({"type": "delta", "text": word + " "}))
            connection.send(json.dumps({"type": "done", "session": session}))

    listener = socket.create_server(("127.0.0.1", 0))
    server = serve(handler, sock=listener, compression=None)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with server:
            yield f"ws://127.0.0.1:{server.socket.getsockname()[1]}/chat", state
    finally:
        thread.join(timeout=5)


@contextmanager
def sse_agent():
    """An agent streaming SSE replies, with memory per conversation_id."""
    memories: dict[str, list[str]] = {}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
            memory = memories.setdefault(str(body.get("conversation_id")), [])
            reply = _reply(memory, str(body.get("text") or ""))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            for word in reply.split(" "):
                event = {"type": "delta", "text": word + " "}
                self.wfile.write(f"data: {json.dumps(event)}\n\n".encode())
                self.wfile.flush()
            self.wfile.write(b'data: {"type": "done"}\n\n')
            self.wfile.flush()

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/stream"
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


@contextmanager
def http_agent(*, stateless: bool = False):
    """An OpenAI-compatible agent; it remembers only what the request's history holds."""

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
            messages = body.get("messages") or []
            history = [] if stateless else messages[:-1]
            memory: list[str] = []
            for message in history:
                found = _CODE.search(str(message.get("content") or ""))
                if found and message.get("role") == "user":
                    memory.append(found.group(0))
            reply = _reply(memory, str((messages[-1] if messages else {}).get("content") or ""))
            payload = json.dumps(
                {"choices": [{"message": {"role": "assistant", "content": reply}}]}
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/v1/chat/completions"
    finally:
        server.shutdown()
        thread.join()
        server.server_close()
