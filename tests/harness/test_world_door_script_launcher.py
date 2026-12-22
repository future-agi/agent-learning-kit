"""Tests for running script-started agents through the world door launcher."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from fi.alk.harness import in_process_door_bootstrap as bootstrap_mod
from fi.alk.harness.bundle_author_v2 import (
    DOOR_SCRIPT_LAUNCHER,
    door_unreached_tools,
    run_bound_script_as_module,
    with_in_process_door,
    wrap_bound_script_for_door,
)
from fi.alk.harness.compose_plan import ComposePlan, SourceProcess
from fi.alk.harness.job_spec import ToolEntrypoint


def _bound(
    module: str,
    name: str = "fetch_ticket",
    callable_path: str = "fetch_ticket",
) -> list[dict[str, str]]:
    return [{"name": name, "module": module, "callable": callable_path}]


class _DoorRecorder:
    """Minimal local HTTP server recording `/begin`, `/end`, and `/mcp` door calls."""

    def __init__(self) -> None:
        self.events: list[tuple[str, dict]] = []
        recorder = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                body = (
                    json.loads(self.rfile.read(length).decode("utf-8"))
                    if length
                    else {}
                )
                recorder.events.append((self.path, body))
                if self.path == "/mcp":
                    args = body.get("params", {}).get("arguments", {})
                    text = json.dumps({"routed": True, "args": args})
                    response_obj = {
                        "jsonrpc": "2.0",
                        "id": body.get("id", 1),
                        "result": {"content": [{"type": "text", "text": text}]},
                    }
                else:
                    response_obj = {"call_id": f"call-{len(recorder.events)}"}
                payload = json.dumps(response_obj).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

        self._server = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        self._thread = threading.Thread(
            target=self._server.serve_forever, daemon=True
        )
        self._thread.start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


def test_wrap_bound_script_for_door_rewrites_nested_and_flagged_scripts() -> None:
    bound = _bound("src.agent")
    assert wrap_bound_script_for_door(
        ["python", "src/agent.py", "--mode", "fast"], bound
    ) == [
        "python",
        "-m",
        DOOR_SCRIPT_LAUNCHER,
        "src/agent.py",
        "--mode",
        "fast",
    ]
    assert wrap_bound_script_for_door(["python3", "-u", "src/agent.py"], bound) == [
        "python3",
        "-u",
        "-m",
        DOOR_SCRIPT_LAUNCHER,
        "src/agent.py",
    ]
    # Idempotent if already wrapped.
    wrapped = ["python", "-m", DOOR_SCRIPT_LAUNCHER, "src/agent.py"]
    assert wrap_bound_script_for_door(wrapped, bound) == wrapped


def test_wrap_bound_script_for_door_rewrites_shell_wrapped_script() -> None:
    bound = _bound("src.agent")
    result = wrap_bound_script_for_door(
        ["sh", "-c", "python -u src/agent.py --port 8080"], bound
    )
    assert result == [
        "sh",
        "-c",
        f"python -u -m {DOOR_SCRIPT_LAUNCHER} src/agent.py --port 8080",
    ]


def test_run_bound_script_as_module_unchanged_for_nested_and_reserved() -> None:
    assert run_bound_script_as_module(
        ["python", "src/agent.py"], _bound("src.agent")
    ) == [
        "python",
        "src/agent.py",
    ]
    assert run_bound_script_as_module(["python", "test.py"], _bound("test")) == [
        "python",
        "test.py",
    ]


def test_with_in_process_door_wraps_nested_script_and_clears_unreached() -> None:
    entrypoint = ToolEntrypoint(
        name="fetch_ticket",
        module="src.agent",
        callable="fetch_ticket",
        description="Fetch a ticket",
    )
    plan = ComposePlan(
        control_service="agent",
        processes=(
            SourceProcess(
                name="agent",
                run_command=["python", "src/agent.py", "--port", "8080"],
                environment={},
            ),
        ),
        capabilities={},
    )
    updated = with_in_process_door(plan, (entrypoint,))
    agent_proc = next(p for p in updated.processes if p.name == "agent")
    assert agent_proc.run_command == [
        "python",
        "-m",
        DOOR_SCRIPT_LAUNCHER,
        "src/agent.py",
        "--port",
        "8080",
    ]
    assert door_unreached_tools(updated, (entrypoint,)) == []


def test_launcher_records_door_events_and_preserves_main_argv_and_sibling_imports(
    tmp_path: Path,
) -> None:
    app_dir = tmp_path / "src"
    app_dir.mkdir()
    (app_dir / "helper_mod.py").write_text(
        "VALUE = 'from-sibling'\n", encoding="utf-8"
    )
    script = app_dir / "agent.py"
    script.write_text(
        "import json\n"
        "import sys\n"
        "import helper_mod\n"
        "\n"
        "REGISTRY = []\n"
        "\n"
        "def framework_tool(fn):\n"
        "    REGISTRY.append(fn)\n"
        "    return fn\n"
        "\n"
        "@framework_tool\n"
        "def fetch_ticket(ticket_id: str) -> dict:\n"
        "    return {'id': ticket_id, 'helper': helper_mod.VALUE}\n"
        "\n"
        "if __name__ == '__main__':\n"
        "    res = REGISTRY[0](sys.argv[1])\n"
        "    print(json.dumps({'name': __name__, 'argv': sys.argv[1:], 'res': res}))\n",
        encoding="utf-8",
    )

    recorder = _DoorRecorder()
    try:
        bootstrap_dir = str(Path(bootstrap_mod.__file__).resolve().parent)
        env = {
            **os.environ,
            "PYTHONPATH": bootstrap_dir,
            "ALK_WORLD_DOOR_URL": recorder.url,
            "ALK_WORLD_DOOR_BINDINGS": json.dumps(_bound("src.agent")),
        }
        proc = subprocess.run(
            [sys.executable, "-m", DOOR_SCRIPT_LAUNCHER, "src/agent.py", "T-42"],
            cwd=str(tmp_path),
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
            check=True,
        )
    finally:
        recorder.close()

    output = json.loads(proc.stdout.strip())
    assert output["name"] == "__main__"
    assert output["argv"] == ["T-42"]
    assert output["res"] == {"id": "T-42", "helper": "from-sibling"}
    paths = [path for path, _ in recorder.events]
    assert "/begin" in paths
    assert "/end" in paths
    begin_payload = next(body for path, body in recorder.events if path == "/begin")
    assert begin_payload["tool"] == "fetch_ticket"


def test_launcher_routes_under_mcp_mode_without_exiting(tmp_path: Path) -> None:
    app_dir = tmp_path / "src"
    app_dir.mkdir()
    script = app_dir / "agent.py"
    script.write_text(
        "import json\n"
        "import sys\n"
        "\n"
        "def fetch_ticket(ticket_id: str) -> dict:\n"
        "    raise AssertionError('local tool body must not run under mcp route')\n"
        "\n"
        "if __name__ == '__main__':\n"
        "    res = fetch_ticket(sys.argv[1])\n"
        "    print(json.dumps({'name': __name__, 'res': res}))\n",
        encoding="utf-8",
    )

    recorder = _DoorRecorder()
    try:
        bootstrap_dir = str(Path(bootstrap_mod.__file__).resolve().parent)
        env = {
            **os.environ,
            "PYTHONPATH": bootstrap_dir,
            "ALK_WORLD_DOOR_URL": recorder.url,
            "ALK_WORLD_DOOR_ROUTE": "mcp",
            "ALK_WORLD_DOOR_BINDINGS": json.dumps(_bound("src.agent")),
        }
        proc = subprocess.run(
            [sys.executable, "-m", DOOR_SCRIPT_LAUNCHER, "src/agent.py", "T-99"],
            cwd=str(tmp_path),
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
            check=True,
        )
    finally:
        recorder.close()

    output = json.loads(proc.stdout.strip())
    assert output["name"] == "__main__"
    assert output["res"] == {"routed": True, "args": {"ticket_id": "T-99"}}
    mcp_calls = [body for path, body in recorder.events if path == "/mcp"]
    assert len(mcp_calls) == 1
    assert mcp_calls[0]["params"]["name"] == "fetch_ticket"
