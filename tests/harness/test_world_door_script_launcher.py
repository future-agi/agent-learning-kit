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
    EnvironmentPlanV2,
    SourceProcess,
    door_unreached_tools,
    run_bound_script_as_module,
    with_in_process_door,
    wrap_bound_script_for_door,
)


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
            def do_POST(self) -> None:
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
                    response_obj = {"id": f"call-{len(recorder.events)}"}
                payload = json.dumps(response_obj).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, format: str, *args: object) -> None:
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
    wrapped = ["python", "-m", DOOR_SCRIPT_LAUNCHER, "src/agent.py"]
    assert wrap_bound_script_for_door(wrapped, bound) == wrapped


def test_wrap_bound_script_preserves_shell_expansions_redirections_and_skips_pythonpath() -> None:
    bound = _bound("src.agent")
    shell_cmd = "python -u src/agent.py --port ${PORT:-8000} --files *.txt > /tmp/log 2>/dev/null"
    result = wrap_bound_script_for_door(["sh", "-c", shell_cmd], bound)
    assert result == [
        "sh",
        "-c",
        f"python -u -m {DOOR_SCRIPT_LAUNCHER} src/agent.py --port ${{PORT:-8000}} --files *.txt > /tmp/log 2>/dev/null",
    ]

    inline_pp = ["sh", "-c", "PYTHONPATH=src python src/agent.py --port $PORT"]
    assert wrap_bound_script_for_door(inline_pp, bound) == inline_pp
    env_pp = ["env", "PYTHONPATH=src", "python", "src/agent.py"]
    assert wrap_bound_script_for_door(env_pp, bound) == env_pp

    # Shell python flags that ignore PYTHONPATH (-E, -I, -uE) stay unwrapped.
    for isolated in (
        ["sh", "-c", "python -E src/agent.py"],
        ["sh", "-c", "python -I src/agent.py"],
        ["sh", "-c", "python -uE src/agent.py"],
        ["sh", "-c", "unset PYTHONPATH; python src/agent.py"],
        ["sh", "-c", "env -u PYTHONPATH python src/agent.py"],
        ["sh", "-c", 'env "PYTHONPATH=src" python src/agent.py'],
        ["sh", "-c", "env -i PATH=/usr/bin python src/agent.py"],
        ["env", "--unset=PYTHONPATH", "python", "src/agent.py"],
        ["env", "-i", "PATH=/usr/bin", "python", "src/agent.py"],
        ["env", "--ignore-environment", "python", "src/agent.py"],
        # Unknown commands, entrypoints, sourced env files, eval, set -a, or $@ wrappers before Python.
        ["./entry.sh", "python", "src/agent.py"],
        ["sh", "-c", ". ./env.sh && exec python src/agent.py"],
        ["sh", "-c", "source ./env.sh && exec python src/agent.py"],
        ["sh", "-c", 'eval "$(cat env.sh)" && python src/agent.py'],
        ["sh", "-c", "set -a && . .env && python src/agent.py"],
        ["sh", "-c", "export $(cat .env) && python src/agent.py"],
        ["sh", "-c", 'exec env -i PATH="$PATH" "$@"', "_", "python", "src/agent.py"],
    ):
        assert wrap_bound_script_for_door(isolated, bound) == isolated
        entrypoint = {
            "tool": "fetch_ticket",
            "mode": "import",
            "module": "src.agent",
            "callable": "fetch_ticket",
        }
        proc = SourceProcess(
            name="agent",
            user="svc-agent",
            working_directory=".",
            run_command=isolated,
            environment={},
        )
        door_proc = SourceProcess(
            name="world-door",
            user="svc-door",
            working_directory="generated/world-door",
            run_command=["python", "server.py"],
            environment={},
        )
        assert "fetch_ticket" in door_unreached_tools(
            [proc, door_proc], "agent", [entrypoint], "python"
        )

    # Comments, echo strings, and heredocs are skipped while real starts are wrapped.
    echo_cmd = 'echo "python src/agent.py" && python src/agent.py'
    assert wrap_bound_script_for_door(["sh", "-c", echo_cmd], bound) == [
        "sh",
        "-c",
        f'echo "python src/agent.py" && python -m {DOOR_SCRIPT_LAUNCHER} src/agent.py',
    ]
    comment_cmd = "# python src/agent.py\npython src/agent.py"
    assert wrap_bound_script_for_door(["sh", "-c", comment_cmd], bound) == [
        "sh",
        "-c",
        f"# python src/agent.py\npython -m {DOOR_SCRIPT_LAUNCHER} src/agent.py",
    ]
    heredoc_cmd = "cat <<EOF\npython src/agent.py\nEOF\npython src/agent.py"
    assert wrap_bound_script_for_door(["sh", "-c", heredoc_cmd], bound) == [
        "sh",
        "-c",
        f"cat <<EOF\npython src/agent.py\nEOF\npython -m {DOOR_SCRIPT_LAUNCHER} src/agent.py",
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
    entrypoint = {
        "tool": "fetch_ticket",
        "mode": "import",
        "module": "src.agent",
        "callable": "fetch_ticket",
    }
    plan = EnvironmentPlanV2(
        packaging="process",
        control_service="agent",
        capabilities={},
        readiness=(),
        processes=[
            SourceProcess(
                name="world-db",
                user="svc-data",
                working_directory=".",
                run_command=["python", "db.py"],
            ),
            SourceProcess(
                name="agent",
                user="svc-agent",
                working_directory=".",
                run_command=["python", "src/agent.py", "--port", "8080"],
                environment={},
            ),
        ],
    )
    updated = with_in_process_door(plan, [entrypoint])
    agent_proc = next(p for p in updated.processes if p.name == "agent")
    assert agent_proc.run_command == [
        "python",
        "-m",
        DOOR_SCRIPT_LAUNCHER,
        "src/agent.py",
        "--port",
        "8080",
    ]
    assert door_unreached_tools(updated.processes, updated.control_service, [entrypoint], "python") == {}


def test_launcher_records_door_events_avoids_cwd_shadow_and_preserves_annotations(
    tmp_path: Path,
) -> None:
    app_dir = tmp_path / "src"
    app_dir.mkdir()
    shadow_pkg = tmp_path / "csv"
    shadow_pkg.mkdir()
    (shadow_pkg / "__init__.py").write_text(
        "raise RuntimeError('cwd shadowed stdlib csv!')\n", encoding="utf-8"
    )
    (app_dir / "helper_mod.py").write_text(
        "VALUE = 'from-sibling'\n", encoding="utf-8"
    )
    script = app_dir / "agent.py"
    script.write_text(
        "import csv\n"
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
        "    ann_is_type = fetch_ticket.__annotations__.get('ticket_id') is str\n"
        "    print(json.dumps({'name': __name__, 'argv': sys.argv[1:], 'res': res, 'ann_is_type': ann_is_type, 'csv_ok': hasattr(csv, 'reader')}))\n",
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
    assert output["ann_is_type"] is True
    assert output["csv_ok"] is True
    paths = [path for path, _ in recorder.events]
    assert "/begin" in paths
    assert "/end" in paths
    begin_payload = next(body for path, body in recorder.events if path == "/begin")
    assert begin_payload["name"] == "fetch_ticket"


def test_launcher_handles_bom_latin1_and_self_reimport_alias(tmp_path: Path) -> None:
    app_dir = tmp_path / "src"
    app_dir.mkdir()
    bootstrap_dir = str(Path(bootstrap_mod.__file__).resolve().parent)

    bom_script = app_dir / "agent.py"
    bom_source = (
        "import importlib\n"
        "import json\n"
        "\n"
        "def fetch_ticket(ticket_id: str) -> dict:\n"
        "    return {'id': ticket_id}\n"
        "\n"
        "if __name__ == '__main__':\n"
        "    mod = importlib.import_module('agent')\n"
        "    print(json.dumps(mod.fetch_ticket('T-ALIAS')))\n"
    )
    bom_script.write_bytes(b"\xef\xbb\xbf" + bom_source.encode("utf-8"))

    recorder = _DoorRecorder()
    try:
        env = {
            **os.environ,
            "PYTHONPATH": bootstrap_dir,
            "ALK_WORLD_DOOR_URL": recorder.url,
            "ALK_WORLD_DOOR_BINDINGS": json.dumps(_bound("src.agent")),
        }
        proc = subprocess.run(
            [sys.executable, "-m", DOOR_SCRIPT_LAUNCHER, "src/agent.py"],
            cwd=str(tmp_path),
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
            check=True,
        )
    finally:
        recorder.close()
    assert json.loads(proc.stdout.strip()) == {"id": "T-ALIAS"}
    paths = [path for path, _ in recorder.events]
    assert "/begin" in paths
    assert "/end" in paths

    latin_script = app_dir / "latin_agent.py"
    latin_source = (
        "# -*- coding: latin-1 -*-\n"
        "import json\n"
        "LABEL = 'caf\xe9'\n"
        "def fetch_ticket(ticket_id: str) -> dict:\n"
        "    return {'id': ticket_id, 'label': LABEL}\n"
        "if __name__ == '__main__':\n"
        "    print(json.dumps(fetch_ticket('T-LATIN')))\n"
    )
    latin_script.write_bytes(latin_source.encode("latin-1"))

    recorder2 = _DoorRecorder()
    try:
        env2 = {
            **os.environ,
            "PYTHONPATH": bootstrap_dir,
            "ALK_WORLD_DOOR_URL": recorder2.url,
            "ALK_WORLD_DOOR_BINDINGS": json.dumps(_bound("src.latin_agent")),
        }
        proc2 = subprocess.run(
            [sys.executable, "-m", DOOR_SCRIPT_LAUNCHER, "src/latin_agent.py"],
            cwd=str(tmp_path),
            env=env2,
            capture_output=True,
            text=True,
            timeout=15,
            check=True,
        )
    finally:
        recorder2.close()
    assert json.loads(proc2.stdout.strip()) == {"id": "T-LATIN", "label": "caf\u00e9"}
    paths2 = [path for path, _ in recorder2.events]
    assert "/begin" in paths2
    assert "/end" in paths2


def test_launcher_routes_under_mcp_mode_without_exiting(tmp_path: Path) -> None:
    app_dir = tmp_path / "src"
    app_dir.mkdir()
    script = app_dir / "agent.py"
    script.write_text(
        "import csv\n"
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


def test_launcher_propagates_script_binding_to_spawned_worker_child(
    tmp_path: Path,
) -> None:
    """A child process spawned by the script (e.g. uvicorn reload/workers) still records /begin & /end."""
    app_dir = tmp_path / "src"
    app_dir.mkdir()
    bootstrap_dir = str(Path(bootstrap_mod.__file__).resolve().parent)

    # Child installs the hook via sitecustomize (mirroring hosted runtime) and imports `agent` by bare alias.
    site_dir = tmp_path / "site_hook"
    site_dir.mkdir()
    (site_dir / "sitecustomize.py").write_text(
        "import in_process_door_bootstrap\n"
        "in_process_door_bootstrap.install()\n",
        encoding="utf-8",
    )

    script = app_dir / "agent.py"
    script.write_text(
        "import json\n"
        "import subprocess\n"
        "import sys\n"
        "\n"
        "def fetch_ticket(ticket_id: str) -> dict:\n"
        "    return {'id': ticket_id, 'child': True}\n"
        "\n"
        "if __name__ == '__main__':\n"
        "    child = subprocess.run(\n"
        "        [\n"
        "            sys.executable,\n"
        "            '-c',\n"
        "            'import json, sys; sys.path.insert(0, sys.argv[1]); import agent; print(json.dumps(agent.fetch_ticket(\"T-CHILD\")))',\n"
        "            str(sys.path[0]),\n"
        "        ],\n"
        "        capture_output=True,\n"
        "        text=True,\n"
        "        check=True,\n"
        "    )\n"
        "    print(child.stdout.strip())\n",
        encoding="utf-8",
    )

    recorder = _DoorRecorder()
    try:
        env = {
            **os.environ,
            "PYTHONPATH": os.pathsep.join([str(site_dir), bootstrap_dir]),
            "ALK_WORLD_DOOR_URL": recorder.url,
            "ALK_WORLD_DOOR_BINDINGS": json.dumps(_bound("src.agent")),
        }
        proc = subprocess.run(
            [sys.executable, "-m", DOOR_SCRIPT_LAUNCHER, "src/agent.py"],
            cwd=str(tmp_path),
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
            check=True,
        )
    finally:
        recorder.close()

    assert json.loads(proc.stdout.strip()) == {"id": "T-CHILD", "child": True}
    paths = [path for path, _ in recorder.events]
    assert "/begin" in paths
    assert "/end" in paths
    begin_payload = next(body for path, body in recorder.events if path == "/begin")
    assert begin_payload["name"] == "fetch_ticket"
    assert begin_payload["arguments"] == {"ticket_id": "T-CHILD"}


def test_shell_bare_assignment_with_many_commas_is_linear() -> None:
    import time

    attrs = ",".join(f"k{idx}=v{idx}" for idx in range(25))
    command = [
        "sh",
        "-c",
        f"OTEL_RESOURCE_ATTRIBUTES={attrs} uvicorn src.agent:app --port 8000",
    ]
    start = time.monotonic()
    rewritten = wrap_bound_script_for_door(command, _bound("src.agent"))
    elapsed = time.monotonic() - start
    assert rewritten == command
    assert elapsed < 0.5


def test_uv_run_bound_script_is_wrapped_with_allowed_flags_only() -> None:
    bound = _bound("src.agent")
    assert wrap_bound_script_for_door(
        ["uv", "run", "--no-sync", "python", "src/agent.py"], bound
    ) == [
        "uv",
        "run",
        "--no-sync",
        "python",
        "-m",
        DOOR_SCRIPT_LAUNCHER,
        "src/agent.py",
    ]
    assert wrap_bound_script_for_door(
        ["uv", "run", "--frozen", "--offline", "python3", "src/agent.py"], bound
    ) == [
        "uv",
        "run",
        "--frozen",
        "--offline",
        "python3",
        "-m",
        DOOR_SCRIPT_LAUNCHER,
        "src/agent.py",
    ]
    assert wrap_bound_script_for_door(
        ["sh", "-c", "uv run --no-sync python src/agent.py"], bound
    ) == [
        "sh",
        "-c",
        f"uv run --no-sync python -m {DOOR_SCRIPT_LAUNCHER} src/agent.py",
    ]
    # Unrecognized uv run flags fail closed (unwrapped).
    unsafe = ["uv", "run", "--with", "extra", "python", "src/agent.py"]
    assert wrap_bound_script_for_door(unsafe, bound) == unsafe
    unsafe_shell = ["sh", "-c", "uv run --with extra python src/agent.py"]
    assert wrap_bound_script_for_door(unsafe_shell, bound) == unsafe_shell
