"""Unit tests for Wave 2B general ALK entrypoint & adapter capabilities."""

from __future__ import annotations

import base64
import hashlib
import importlib
import json
import os
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from fi.alk.harness import asgi_http_adapter, streamlit_http_adapter
from fi.alk.harness.bundle_author_v2 import (
    _asgi_adapter_source,
    _extract_asgi_adapter_target,
    _is_streamlit_command,
    _package_process_sources,
    _streamlit_adapter_source,
    resolve_environment_plan,
)
from fi.alk.harness.contract import AgentContract, Runtime, RuntimeInterface
from fi.alk.harness.job import HarnessJob
from fi.alk.harness.runtime_repair import (
    RuntimePlanPatch,
    _contract_hash,
    validate_runtime_plan_patch,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
CALLBACK_ADAPTER = REPO_ROOT / "src/fi/alk/harness/callback_http_adapter.py"
SUBPROCESS_ADAPTER = REPO_ROOT / "src/fi/alk/harness/subprocess_http_adapter.py"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _job() -> HarnessJob:
    return HarnessJob.model_validate(
        {
            "job_id": "wave2b-test",
            "run_id": "run-wave2b",
            "execution": "hosted",
            "source": {"kind": "archive", "archive_artifact_id": "source-1"},
            "agent": {"connector": "auto", "secret_refs": {}},
            "scenario_count": 1,
            "metadata": {},
            "runtime": {
                "isolation": "dedicated_vm",
                "cpu_units": 2,
                "memory_mb": 4096,
                "parallelism": 1,
            },
        }
    )


def _http_json(
    url: str, *, payload: dict[str, Any] | None = None
) -> tuple[int, dict[str, Any]]:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    if payload is None:
        req = urllib.request.Request(url, method="GET")
    else:
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
    try:
        with opener.open(req, timeout=10) as resp:
            return int(resp.status), json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return int(exc.code), json.loads(exc.read().decode("utf-8"))


# ---------------------------------------------------------------------------
# 1. subprocess_http_adapter: argv prompt templates + TimeoutExpired diagnostics
# ---------------------------------------------------------------------------


def test_subprocess_adapter_argv_placeholders_and_no_double_expand(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ALK_SUBPROCESS_COMMAND", json.dumps(["echo", "ok"]))
    import fi.alk.harness.subprocess_http_adapter as mod

    mod = importlib.reload(mod)

    expanded, changed = mod._expand_command(
        [
            "agent_s",
            "--task",
            "{{user_message}}",
            "--alt={user_message}",
            "--env",
            "$ALK_USER_MESSAGE",
            "--braced",
            "${ALK_USER_MESSAGE}",
            "--canon",
            "{{new_message_content}}",
            "--keep",
            "$ALK_USER_MESSAGE_EXTRA",
        ],
        "say {user_message} & $ALK_USER_MESSAGE",
    )
    assert changed is True
    assert expanded == [
        "agent_s",
        "--task",
        "say {user_message} & $ALK_USER_MESSAGE",
        "--alt=say {user_message} & $ALK_USER_MESSAGE",
        "--env",
        "say {user_message} & $ALK_USER_MESSAGE",
        "--braced",
        "say {user_message} & $ALK_USER_MESSAGE",
        "--canon",
        "say {user_message} & $ALK_USER_MESSAGE",
        "--keep",
        "$ALK_USER_MESSAGE_EXTRA",
    ]

    unchanged, had_placeholder = mod._expand_command(["python", "cli.py"], "hello")
    assert had_placeholder is False
    assert unchanged == ["python", "cli.py"]


def test_subprocess_adapter_live_argv_substitution_and_backward_compat(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cli = tmp_path / "echo_cli.py"
    cli.write_text(
        "import json, sys\n"
        "stdin_text = sys.stdin.read().strip()\n"
        "print(json.dumps({'argv': sys.argv[1:], 'stdin': stdin_text}))\n",
        encoding="utf-8",
    )

    monkeypatch.setenv(
        "ALK_SUBPROCESS_COMMAND",
        json.dumps([sys.executable, str(cli), "--task", "{{user_message}}"]),
    )
    import fi.alk.harness.subprocess_http_adapter as mod

    mod = importlib.reload(mod)
    out = mod._invoke({"new_message": {"role": "user", "content": "open calculator"}})
    parsed = json.loads(out["content"])
    assert parsed["argv"] == ["--task", "open calculator"]
    assert json.loads(parsed["stdin"])["new_message"]["content"] == "open calculator"

    # Backward-compatible mode without placeholders
    monkeypatch.setenv(
        "ALK_SUBPROCESS_COMMAND",
        json.dumps([sys.executable, str(cli), "--plain"]),
    )
    mod = importlib.reload(mod)
    out_plain = mod._invoke({"new_message": {"role": "user", "content": "hi there"}})
    parsed_plain = json.loads(out_plain["content"])
    assert parsed_plain["argv"] == ["--plain"]
    assert json.loads(parsed_plain["stdin"])["new_message"]["content"] == "hi there"


def test_subprocess_adapter_timeout_includes_stdout_and_stderr_tail(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    hanger = tmp_path / "hang.py"
    hanger.write_text(
        "import sys, time\n"
        "print('partial stdout line', flush=True)\n"
        "print('waiting for display :99', file=sys.stderr, flush=True)\n"
        "time.sleep(10)\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("ALK_SUBPROCESS_COMMAND", json.dumps([sys.executable, str(hanger)]))
    monkeypatch.setenv("ALK_SUBPROCESS_TIMEOUT_SECONDS", "0.5")
    import fi.alk.harness.subprocess_http_adapter as mod

    mod = importlib.reload(mod)
    with pytest.raises(RuntimeError) as exc_info:
        mod._invoke({"new_message": {"role": "user", "content": "go"}})
    msg = str(exc_info.value)
    assert "submitted command timed out after" in msg
    assert "partial stdout line" in msg
    assert "waiting for display :99" in msg


# ---------------------------------------------------------------------------
# 2. callback_http_adapter: SystemExit & uninstantiable class diagnostics
# ---------------------------------------------------------------------------


def test_callback_adapter_catches_system_exit_and_stays_alive(tmp_path: Path) -> None:
    (tmp_path / "cli_mod.py").write_text(
        "import sys\n"
        "def main():\n"
        "    sys.exit(2)\n",
        encoding="utf-8",
    )
    script = tmp_path / "adapter.py"
    script.write_text(CALLBACK_ADAPTER.read_text(encoding="utf-8"), encoding="utf-8")
    port = _free_port()
    proc = subprocess.Popen(
        [sys.executable, str(script)],
        env={
            "PATH": os.environ.get("PATH", ""),
            "PYTHONPATH": str(tmp_path),
            "PORT": str(port),
            "ALK_CALLBACK_ENTRYPOINT": "cli_mod:main",
        },
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            try:
                status, _ = _http_json(f"http://127.0.0.1:{port}/health")
                if status == 200:
                    break
            except Exception:
                time.sleep(0.1)
        else:
            pytest.fail("callback_http_adapter did not become healthy")

        status, body = _http_json(
            f"http://127.0.0.1:{port}/invoke",
            payload={"new_message": {"role": "user", "content": "hello"}},
        )
        assert status == 500
        assert "sys.exit" in body["error"]
        assert "interface.kind='command'" in body["error"]

        # Server must still be alive after catching SystemExit!
        health_status, health_body = _http_json(f"http://127.0.0.1:{port}/health")
        assert health_status == 200
        assert health_body == {"status": "ok"}
    finally:
        proc.terminate()
        proc.wait(timeout=5)


def test_callback_adapter_uninstantiable_class_and_import_exit_diagnostics(
    tmp_path: Path,
) -> None:
    (tmp_path / "needs_args.py").write_text(
        "class AgentS3:\n"
        "    def __init__(self, model, platform):\n"
        "        self.model = model\n"
        "    def predict(self, instruction):\n"
        "        return instruction\n",
        encoding="utf-8",
    )
    (tmp_path / "exit_on_import.py").write_text(
        "import sys\nsys.exit(1)\n",
        encoding="utf-8",
    )
    script = tmp_path / "adapter.py"
    script.write_text(CALLBACK_ADAPTER.read_text(encoding="utf-8"), encoding="utf-8")

    for target, expected_snippet in (
        ("needs_args:AgentS3", "requires constructor arguments"),
        ("needs_args:AgentS3.predict", "interface.kind='command'"),
        ("exit_on_import:main", "invoked sys.exit"),
    ):
        completed = subprocess.run(
            [sys.executable, str(script)],
            env={
                "PATH": os.environ.get("PATH", ""),
                "PYTHONPATH": str(tmp_path),
                "PORT": str(_free_port()),
                "ALK_CALLBACK_ENTRYPOINT": target,
            },
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        assert completed.returncode != 0
        assert expected_snippet in completed.stderr


# ---------------------------------------------------------------------------
# 3. asgi_http_adapter + bundle_author_v2 wiring
# ---------------------------------------------------------------------------


def test_asgi_adapter_resolves_plain_class_attr_and_factory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / "sample_asgi.py").write_text(
        "async def plain_app(scope, receive, send):\n"
        "    return 'plain'\n"
        "\n"
        "class PlaygroundServer:\n"
        "    def __init__(self):\n"
        "        self.app = plain_app\n"
        "    @classmethod\n"
        "    def build_app(cls):\n"
        "        return plain_app\n"
        "\n"
        "class NeedsConfig:\n"
        "    def __init__(self, port):\n"
        "        self.app = plain_app\n"
        "\n"
        "def create_app():\n"
        "    return plain_app\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))

    assert asgi_http_adapter.resolve_asgi_app("sample_asgi:plain_app").__name__ == "plain_app"
    assert asgi_http_adapter.resolve_asgi_app("sample_asgi:PlaygroundServer").__name__ == "plain_app"
    assert asgi_http_adapter.resolve_asgi_app("sample_asgi:PlaygroundServer.app").__name__ == "plain_app"
    assert asgi_http_adapter.resolve_asgi_app("sample_asgi:PlaygroundServer.build_app").__name__ == "plain_app"
    assert asgi_http_adapter.resolve_asgi_app("sample_asgi:create_app").__name__ == "plain_app"
    assert (
        asgi_http_adapter.resolve_asgi_app("sample_asgi:create_app", factory=True).__name__
        == "plain_app"
    )

    with pytest.raises(RuntimeError, match="requires constructor arguments"):
        asgi_http_adapter.resolve_asgi_app("sample_asgi:NeedsConfig")


def test_asgi_adapter_parse_uvicorn_args(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PORT", "9123")
    kwargs, factory, app_dirs = asgi_http_adapter.parse_uvicorn_args(
        [
            "--host",
            "0.0.0.0",
            "--port",
            "$PORT",
            "--factory",
            "--app-dir",
            "src",
            "--log-level=debug",
            "--reload",
            "--workers",
            "2",
        ]
    )
    assert kwargs["host"] == "0.0.0.0"
    assert kwargs["port"] == 9123
    assert kwargs["log_level"] == "debug"
    assert "reload" not in kwargs
    assert "workers" not in kwargs
    assert factory is True
    assert app_dirs == ["src"]


def test_bundle_author_wraps_class_and_factory_uvicorn_without_touching_plain_app(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    (source / "cua_agent" / "playground").mkdir(parents=True)
    (source / "pyproject.toml").write_text("[project]\nname='cua'\nversion='0.1'\n")
    (source / "cua_agent" / "__init__.py").write_text("")
    (source / "cua_agent" / "playground" / "__init__.py").write_text("")
    (source / "cua_agent" / "playground" / "server.py").write_text(
        "class PlaygroundServer:\n    pass\napp = object()\n"
    )

    # 1. Class target wraps with asgi_http_adapter
    plan_cls = resolve_environment_plan(
        source,
        _job(),
        contract_modality="chat",
        contract_interface_kind="http",
        contract_runtime={
            "command": [
                "uvicorn",
                "cua_agent.playground.server:PlaygroundServer",
                "--host",
                "0.0.0.0",
                "--port",
                "8000",
            ],
            "interface": {"kind": "http", "protocol": "custom", "port": 8000},
        },
    )
    agent_cls = next(p for p in plan_cls.processes if p.name == "agent")
    assert agent_cls.environment["ALK_ASGI_TARGET"] == "cua_agent.playground.server:PlaygroundServer"
    assert json.loads(agent_cls.environment["ALK_ASGI_ARGS"]) == ["--host", "0.0.0.0"]
    assert agent_cls.run_command[-2:] == ["-c", _asgi_adapter_source()]
    assert agent_cls.fixed_port is None

    # 2. Dotted Class.app target wraps with asgi_http_adapter
    assert _extract_asgi_adapter_target(
        ["python", "-m", "uvicorn", "cua_agent.playground.server:PlaygroundServer.app", "--port=8080"]
    ) == ("cua_agent.playground.server:PlaygroundServer.app", [])

    # 3. Lowercase module:app is NOT wrapped
    assert _extract_asgi_adapter_target(["uvicorn", "cua_agent.playground.server:app", "--port", "8080"]) is None


# ---------------------------------------------------------------------------
# 4. streamlit_http_adapter + bundle_author_v2 wiring
# ---------------------------------------------------------------------------


def test_streamlit_command_normalization_and_chromium_resolution(
    tmp_path: Path,
) -> None:
    normalized = streamlit_http_adapter.normalize_streamlit_command(
        [
            "streamlit",
            "run",
            "computer_use_demo/streamlit.py",
            "--server.port",
            "8501",
            "--server.address=0.0.0.0",
            "--server.headless",
            "false",
            "--",
            "--custom-flag",
            "1",
        ],
        43210,
    )
    assert normalized == [
        "streamlit",
        "run",
        "computer_use_demo/streamlit.py",
        "--server.port",
        "43210",
        "--server.address",
        "127.0.0.1",
        "--server.headless",
        "true",
        "--browser.gatherUsageStats",
        "false",
        "--server.fileWatcherType",
        "none",
        "--",
        "--custom-flag",
        "1",
    ]

    shim_dir = tmp_path / "shim"
    real_dir = tmp_path / "real"
    shim_dir.mkdir()
    real_dir.mkdir()
    shim_chrome = shim_dir / "chromium"
    real_chrome = real_dir / "chromium"
    for path in (shim_chrome, real_chrome):
        path.write_text("#!/bin/sh\nexit 0\n")
        path.chmod(0o755)

    resolved = streamlit_http_adapter.resolve_real_chromium(
        {
            "ALK_ADOPTED_SHIM_DIR": str(shim_dir),
            "ALK_REAL_CHROMIUM_BIN": str(real_chrome),
            "CHROME_PATH": str(shim_chrome),
            "PATH": f"{shim_dir}{os.pathsep}{real_dir}",
        }
    )
    assert resolved == str(real_chrome)

    cleaned_env = streamlit_http_adapter._chromium_env(
        {
            "ALK_ADOPTED_SHIM_DIR": str(shim_dir),
            "HTTP_PROXY": "http://127.0.0.1:9999",
            "HTTPS_PROXY": "http://127.0.0.1:9999",
            "CHROME_PATH": str(shim_chrome),
            "PATH": f"{shim_dir}{os.pathsep}{real_dir}",
        }
    )
    assert "HTTP_PROXY" not in cleaned_env
    assert "HTTPS_PROXY" not in cleaned_env
    assert "CHROME_PATH" not in cleaned_env
    assert str(shim_dir) not in cleaned_env["PATH"]
    assert cleaned_env["NO_PROXY"] == "127.0.0.1,localhost"


def _ws_server_send_frame(conn: socket.socket, opcode: int, payload: bytes, fin: bool = True) -> None:
    first = (0x80 if fin else 0x00) | (opcode & 0x0F)
    length = len(payload)
    if length < 126:
        header = bytes([first, length])
    elif length <= 0xFFFF:
        header = bytes([first, 126]) + struct.pack("!H", length)
    else:
        header = bytes([first, 127]) + struct.pack("!Q", length)
    conn.sendall(header + payload)


def _ws_server_recv_frame(conn: socket.socket) -> tuple[int, bytes]:
    def recv_exact(n: int) -> bytes:
        buf = bytearray()
        while len(buf) < n:
            chunk = conn.recv(n - len(buf))
            if not chunk:
                raise EOFError
            buf.extend(chunk)
        return bytes(buf)

    head = recv_exact(2)
    opcode = head[0] & 0x0F
    masked = bool(head[1] & 0x80)
    length = head[1] & 0x7F
    if length == 126:
        length = struct.unpack("!H", recv_exact(2))[0]
    elif length == 127:
        length = struct.unpack("!Q", recv_exact(8))[0]
    mask = recv_exact(4) if masked else b""
    payload = recv_exact(length)
    if masked:
        payload = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
    return opcode, payload


def test_streamlit_stdlib_cdp_websocket_client() -> None:
    port = _free_port()
    pongs: list[bytes] = []

    def _serve_ws() -> None:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as srv:
            srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            srv.bind(("127.0.0.1", port))
            srv.listen(1)
            conn, _ = srv.accept()
            with conn:
                raw = b""
                while b"\r\n\r\n" not in raw:
                    raw += conn.recv(4096)
                key = ""
                for line in raw.decode("latin-1").splitlines():
                    if line.lower().startswith("sec-websocket-key:"):
                        key = line.split(":", 1)[1].strip()
                accept = base64.b64encode(
                    hashlib.sha1(
                        (key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")
                    ).digest()
                ).decode("ascii")
                conn.sendall(
                    (
                        "HTTP/1.1 101 Switching Protocols\r\n"
                        "Upgrade: websocket\r\n"
                        "Connection: Upgrade\r\n"
                        f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
                    ).encode("ascii")
                )
                opcode, payload = _ws_server_recv_frame(conn)
                assert opcode == 0x1
                req = json.loads(payload.decode("utf-8"))
                # Send a ping first, an unsolicited event, then a fragmented response!
                _ws_server_send_frame(conn, 0x9, b"hi")
                pong_op, pong_payload = _ws_server_recv_frame(conn)
                assert pong_op == 0xA
                pongs.append(pong_payload)

                _ws_server_send_frame(
                    conn, 0x1, json.dumps({"method": "Page.loadEventFired"}).encode("utf-8")
                )
                resp_bytes = json.dumps(
                    {"id": req["id"], "result": {"result": {"value": "hello-cdp"}}}
                ).encode("utf-8")
                mid = len(resp_bytes) // 2
                _ws_server_send_frame(conn, 0x1, resp_bytes[:mid], fin=False)
                _ws_server_send_frame(conn, 0x0, resp_bytes[mid:], fin=True)

    thread = threading.Thread(target=_serve_ws, daemon=True)
    thread.start()
    time.sleep(0.05)

    client = streamlit_http_adapter.CDPClient(f"ws://127.0.0.1:{port}/devtools/page/1")
    try:
        value = client.evaluate("1 + 1")
        assert value == "hello-cdp"
        assert pongs == [b"hi"]
    finally:
        client.close()
        thread.join(timeout=3)


def test_streamlit_bridge_health_invoke_and_early_exit(tmp_path: Path) -> None:
    fake_st = tmp_path / "fake_streamlit.py"
    fake_st.write_text(
        "import sys\n"
        "from http.server import BaseHTTPRequestHandler, HTTPServer\n"
        "port = int(sys.argv[sys.argv.index('--server.port') + 1])\n"
        "class H(BaseHTTPRequestHandler):\n"
        "    def do_GET(self):\n"
        "        self.send_response(200 if self.path == '/_stcore/health' else 404)\n"
        "        self.end_headers()\n"
        "        self.wfile.write(b'ok')\n"
        "    def log_message(self, *a): return\n"
        "HTTPServer(('127.0.0.1', port), H).serve_forever()\n",
        encoding="utf-8",
    )

    class _StubDriver:
        def __init__(self) -> None:
            self.calls: list[tuple[str, str, str]] = []
            self.closed = False

        def send_turn(
            self, *, url: str, utterance: str, thread_id: str, timeout: float, settle_seconds: float
        ) -> str:
            self.calls.append((url, utterance, thread_id))
            return f"assistant:{utterance}"

        def close(self) -> None:
            self.closed = True

    driver = _StubDriver()
    bridge = streamlit_http_adapter.StreamlitBridge(
        [sys.executable, str(fake_st)],
        startup_timeout_seconds=10.0,
        driver=driver,
    )
    bridge.start()
    try:
        assert bridge.is_healthy() is True

        class _BoundHandler(streamlit_http_adapter.Handler):
            pass

        _BoundHandler.bridge = bridge
        port = _free_port()
        server = ThreadingHTTPServer(("127.0.0.1", port), _BoundHandler)
        srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
        srv_thread.start()
        try:
            h_status, h_body = _http_json(f"http://127.0.0.1:{port}/health")
            assert h_status == 200
            assert h_body == {"status": "ok"}

            inv_status, inv_body = _http_json(
                f"http://127.0.0.1:{port}/invoke",
                payload={
                    "thread_id": "t-1",
                    "new_message": {"role": "user", "content": "check weather"},
                },
            )
            assert inv_status == 200
            assert inv_body == {"content": "assistant:check weather"}
            assert driver.calls == [(bridge.internal_url, "check weather", "t-1")]
        finally:
            server.shutdown()
            server.server_close()
    finally:
        bridge.close()
    assert driver.closed is True

    # Early exit surfaces stderr diagnostics
    broken = streamlit_http_adapter.StreamlitBridge(
        [sys.executable, "-c", "import sys; print('boom missing streamlit', file=sys.stderr); sys.exit(3)"],
        startup_timeout_seconds=5.0,
        driver=_StubDriver(),
    )
    with pytest.raises(RuntimeError, match="boom missing streamlit"):
        broken.start()


def test_bundle_author_detects_and_packages_streamlit_command(tmp_path: Path) -> None:
    assert _is_streamlit_command(["streamlit", "run", "computer_use_demo/streamlit.py"])
    assert _is_streamlit_command([".venv/bin/streamlit", "run", "app.py"])
    assert _is_streamlit_command(["python3", "-m", "streamlit", "run", "app.py"])
    assert _is_streamlit_command(["uv", "run", "--no-sync", "streamlit", "run", "app.py"])
    assert not _is_streamlit_command(["python", "app.py"])

    source = tmp_path / "source"
    (source / "computer_use_demo").mkdir(parents=True)
    (source / "requirements.txt").write_text("streamlit==1.38.0\n")
    (source / "computer_use_demo" / "streamlit.py").write_text("import streamlit as st\n")

    plan = resolve_environment_plan(
        source,
        _job(),
        contract_modality="chat",
        contract_interface_kind="command",
        contract_runtime={
            "command": ["streamlit", "run", "computer_use_demo/streamlit.py"],
            "interface": {"kind": "command"},
        },
    )
    agent = next(p for p in plan.processes if p.name == "agent")
    assert agent.run_command[-2:] == ["-c", _streamlit_adapter_source()]
    assert json.loads(agent.environment["ALK_STREAMLIT_COMMAND"]) == [
        "streamlit",
        "run",
        "computer_use_demo/streamlit.py",
    ]
    assert agent.fixed_port is None
    assert any(probe.capability == "target_http" and probe.path == "/health" for probe in plan.readiness)

    # Also supported with interface.kind == "http" and protocol == "fi.alk"
    plan_http = resolve_environment_plan(
        source,
        _job(),
        contract_modality="chat",
        contract_interface_kind="http",
        contract_runtime={
            "command": ["python", "-m", "streamlit", "run", "computer_use_demo/streamlit.py"],
            "interface": {"kind": "http", "protocol": "fi.alk", "port": 8501},
        },
    )
    agent_http = next(p for p in plan_http.processes if p.name == "agent")
    assert agent_http.run_command[-2:] == ["-c", _streamlit_adapter_source()]
    assert "ALK_STREAMLIT_COMMAND" in agent_http.environment

    # _package_process_sources retains the Streamlit script cleanly
    staging = tmp_path / "staging"
    staging.mkdir()
    packaged = _package_process_sources(
        source,
        staging,
        plan,
        Runtime(
            language="python",
            command=["streamlit", "run", "computer_use_demo/streamlit.py"],
            interface=RuntimeInterface(kind="command"),
        ),
    )
    packaged_agent = next(p for p in packaged.processes if p.name == "agent")
    assert (staging / packaged_agent.working_directory / "computer_use_demo" / "streamlit.py").is_file()


# ---------------------------------------------------------------------------
# 5. runtime_repair ingress validation for streamlit & uvicorn class targets
# ---------------------------------------------------------------------------


def test_runtime_repair_ingress_accepts_evidenced_streamlit_and_uvicorn_class(
    tmp_path: Path,
) -> None:
    (tmp_path / "requirements.txt").write_text("streamlit\nuvicorn\n")
    (tmp_path / "app.py").write_text("import streamlit as st\n")
    (tmp_path / "server.py").write_text("class PlaygroundServer:\n    pass\n")

    base_contract = AgentContract(
        runtime=Runtime(
            language="python",
            execution="native",
            command=["python", "app.py"],
            interface=RuntimeInterface(kind="command"),
        )
    )

    st_runtime = base_contract.runtime.model_copy(
        update={
            "command": ["streamlit", "run", "app.py"],
            "interface": RuntimeInterface(kind="command"),
        }
    )
    st_patch = RuntimePlanPatch(
        mode="chat_ingress",
        base_contract_hash=_contract_hash(base_contract),
        runtime=st_runtime,
        evidence_paths=("requirements.txt", "app.py"),
        diagnostic_codes=("chat_ingress_failed",),
        summary="Launch the Streamlit chat UI natively.",
    )
    repaired_st = validate_runtime_plan_patch(
        tmp_path,
        base_contract,
        st_patch,
        allowed_diagnostic_codes={"chat_ingress_failed"},
        allow_ingress_repair=True,
    )
    assert repaired_st.runtime.command == ["streamlit", "run", "app.py"]

    asgi_runtime = base_contract.runtime.model_copy(
        update={
            "command": ["uvicorn", "server:PlaygroundServer", "--host", "0.0.0.0", "--port", "8000"],
            "interface": RuntimeInterface(
                kind="http",
                port=8000,
                path="/run",
                health_path="/health",
                protocol="json_template",
                request_template={"prompt": "{{new_message_content}}"},
                response_path="response",
            ),
        }
    )
    asgi_patch = RuntimePlanPatch(
        mode="chat_ingress",
        base_contract_hash=_contract_hash(base_contract),
        runtime=asgi_runtime,
        evidence_paths=("requirements.txt", "server.py"),
        diagnostic_codes=("chat_ingress_failed",),
        summary="Serve PlaygroundServer ASGI app via uvicorn.",
    )
    repaired_asgi = validate_runtime_plan_patch(
        tmp_path,
        base_contract,
        asgi_patch,
        allowed_diagnostic_codes={"chat_ingress_failed"},
        allow_ingress_repair=True,
    )
    assert repaired_asgi.runtime.command[:2] == ["uvicorn", "server:PlaygroundServer"]
