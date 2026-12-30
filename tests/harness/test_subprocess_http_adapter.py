"""Tests for the embedded subprocess HTTP bridge (`subprocess_http_adapter.py`)."""

from __future__ import annotations

import json
import sys
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from fi.alk.harness.bundle_author_v2 import _subprocess_adapter_source


def _start_adapter(monkeypatch, command: list[str], input_spec: dict | None = None):
    monkeypatch.setenv("ALK_SUBPROCESS_COMMAND", json.dumps(command))
    if input_spec is None:
        monkeypatch.delenv("ALK_SUBPROCESS_INPUT", raising=False)
    else:
        monkeypatch.setenv("ALK_SUBPROCESS_INPUT", json.dumps(input_spec))
    namespace = {"__name__": "compiled_command_bridge"}
    exec(_subprocess_adapter_source(), namespace)
    server = ThreadingHTTPServer(("127.0.0.1", 0), namespace["Handler"])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


def _post_invoke(server: ThreadingHTTPServer, content: str) -> tuple[int, dict]:
    port = server.server_address[1]
    body = json.dumps(
        {
            "thread_id": "t1",
            "messages": [{"role": "user", "content": content}],
            "new_message": {"role": "user", "content": content},
        }
    ).encode("utf-8")
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/invoke",
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def test_temp_file_mode_invokes_argparse_file_cli_and_cleans_up_temp_dir(
    tmp_path: Path, monkeypatch
) -> None:
    cli_script = tmp_path / "file_cli.py"
    cli_script.write_text(
        "import argparse, json, os, stat\n"
        "from pathlib import Path\n"
        "parser = argparse.ArgumentParser()\n"
        "sub = parser.add_subparsers(dest='cmd', required=True)\n"
        "run_parser = sub.add_parser('run')\n"
        "run_parser.add_argument('transcripts', nargs='+', type=Path)\n"
        "args = parser.parse_args()\n"
        "path = args.transcripts[0]\n"
        "dir_mode = stat.S_IMODE(path.parent.stat().st_mode)\n"
        "print(json.dumps({\n"
        "    'filename': path.name,\n"
        "    'parent': str(path.parent),\n"
        "    'dir_mode': dir_mode,\n"
        "    'text': path.read_text(encoding='utf-8'),\n"
        "    'env_msg': os.environ.get('ALK_USER_MESSAGE'),\n"
        "}))\n",
        encoding="utf-8",
    )
    server, thread = _start_adapter(
        monkeypatch,
        command=[sys.executable, str(cli_script), "run"],
        input_spec={"mode": "temp_file", "arg_index": 3, "filename": "transcript.txt"},
    )
    try:
        transcript = "Meeting: Standup\nAttendees: Priya Nair\n\nPriya: I'll fix CI."
        status, body = _post_invoke(server, transcript)
        assert status == 200
        payload = json.loads(body["content"])
        assert payload["filename"] == "transcript.txt"
        assert payload["text"] == transcript
        assert payload["env_msg"] == transcript
        assert payload["dir_mode"] == 0o700
        assert not Path(payload["parent"]).exists()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_temp_file_mode_cleans_up_temp_dir_on_command_failure(
    tmp_path: Path, monkeypatch
) -> None:
    failing_cli = tmp_path / "fail_cli.py"
    failing_cli.write_text(
        "import sys\n"
        "from pathlib import Path\n"
        "path = Path(sys.argv[1])\n"
        "sys.stderr.write(f'TEMP_DIR={path.parent}\\n')\n"
        "sys.exit(2)\n",
        encoding="utf-8",
    )
    server, thread = _start_adapter(
        monkeypatch,
        command=[sys.executable, str(failing_cli)],
        input_spec={"mode": "temp_file", "arg_index": 2, "filename": "input.txt"},
    )
    try:
        status, body = _post_invoke(server, "some transcript")
        assert status == 500
        assert "submitted command exited 2" in body["error"]
        marker = "TEMP_DIR="
        assert marker in body["error"]
        temp_dir = body["error"].split(marker, 1)[1].splitlines()[0].strip()
        assert not Path(temp_dir).exists()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_argv_mode_passes_message_as_literal_argv_without_shell_expansion(
    tmp_path: Path, monkeypatch
) -> None:
    cli_script = tmp_path / "argv_cli.py"
    cli_script.write_text(
        "import json, sys\n"
        "print(json.dumps({'argv': sys.argv[1:], 'stdin': sys.stdin.read()}))\n",
        encoding="utf-8",
    )
    server, thread = _start_adapter(
        monkeypatch,
        command=[sys.executable, str(cli_script), "--prompt", "--json"],
        input_spec={"mode": "argv", "arg_index": 3},
    )
    try:
        hostile_message = "hello; echo pwned && $HOME\n'quoted' \"double\""
        status, body = _post_invoke(server, hostile_message)
        assert status == 200
        payload = json.loads(body["content"])
        assert payload["argv"] == ["--prompt", hostile_message, "--json"]
        assert payload["stdin"] == ""
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_argv_mode_inserts_at_arg_index_one_preserving_sealed_executable(
    tmp_path: Path, monkeypatch
) -> None:
    cli_script = tmp_path / "echo_arg.sh"
    cli_script.write_text("#!/bin/sh\nprintf '%s\\n' \"$1\"\n", encoding="utf-8")
    cli_script.chmod(0o755)
    server, thread = _start_adapter(
        monkeypatch,
        command=[str(cli_script)],
        input_spec={"mode": "argv", "arg_index": 1},
    )
    try:
        status, body = _post_invoke(server, "--help")
        assert status == 200
        assert body["content"] == "--help"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_stdin_text_mode_pipes_raw_utterance(tmp_path: Path, monkeypatch) -> None:
    cli_script = tmp_path / "stdin_cli.py"
    cli_script.write_text(
        "import json, os, sys\n"
        "print(json.dumps({'stdin': sys.stdin.read(), 'env_msg': os.environ.get('ALK_USER_MESSAGE')}))\n",
        encoding="utf-8",
    )
    server, thread = _start_adapter(
        monkeypatch,
        command=[sys.executable, str(cli_script)],
        input_spec={"mode": "stdin_text"},
    )
    try:
        status, body = _post_invoke(server, "raw plain text input")
        assert status == 200
        payload = json.loads(body["content"])
        assert payload["stdin"] == "raw plain text input\n"
        assert payload["env_msg"] == "raw plain text input"

        status2, body2 = _post_invoke(server, "already terminated\n")
        assert status2 == 200
        payload2 = json.loads(body2["content"])
        assert payload2["stdin"] == "already terminated\n"
        assert payload2["env_msg"] == "already terminated\n"

        status3, body3 = _post_invoke(server, "")
        assert status3 == 200
        payload3 = json.loads(body3["content"])
        assert payload3["stdin"] == ""
        assert payload3["env_msg"] == ""
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_stdin_text_mode_empty_utterance_sends_eof_to_line_loop(
    tmp_path: Path, monkeypatch
) -> None:
    cli_script = tmp_path / "line_loop.py"
    cli_script.write_text(
        "import json\n"
        "lines = []\n"
        "while True:\n"
        "    try:\n"
        "        lines.append(input())\n"
        "    except EOFError:\n"
        "        break\n"
        "print(json.dumps({'lines': lines}))\n",
        encoding="utf-8",
    )
    server, thread = _start_adapter(
        monkeypatch,
        command=[sys.executable, str(cli_script)],
        input_spec={"mode": "stdin_text"},
    )
    try:
        status_empty, body_empty = _post_invoke(server, "")
        assert status_empty == 200
        assert json.loads(body_empty["content"]) == {"lines": []}

        status_text, body_text = _post_invoke(server, "check order 42")
        assert status_text == 200
        assert json.loads(body_text["content"]) == {"lines": ["check order 42"]}
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_stdin_text_mode_drives_node_readline_promises_cli(
    tmp_path: Path, monkeypatch
) -> None:
    import shutil

    node = shutil.which("node")
    if node is None:
        pytest.skip("node binary not available")
    cli_script = tmp_path / "readline_cli.mjs"
    cli_script.write_text(
        "import readline from 'node:readline/promises';\n"
        "const rl = readline.createInterface({ input: process.stdin, output: process.stdout });\n"
        "async function promptUser(query) {\n"
        "  try {\n"
        "    return await rl.question(query);\n"
        "  } catch (error) {\n"
        "    if (error?.code === 'ERR_USE_AFTER_CLOSE') return null;\n"
        "    throw error;\n"
        "  }\n"
        "}\n"
        "async function main() {\n"
        "  try {\n"
        "    while (true) {\n"
        "      const msg = await promptUser('Enter your message: ');\n"
        "      if (msg === null) break;\n"
        "      await new Promise((r) => setTimeout(r, 10));\n"
        "      console.log('Agent: answered ' + msg);\n"
        "    }\n"
        "  } finally {\n"
        "    rl.close();\n"
        "  }\n"
        "}\n"
        "main();\n",
        encoding="utf-8",
    )
    server, thread = _start_adapter(
        monkeypatch,
        command=[node, str(cli_script)],
        input_spec={"mode": "stdin_text"},
    )
    try:
        status, body = _post_invoke(server, "what is the status of order 1042?")
        assert status == 200
        assert "Agent: answered what is the status of order 1042?" in body["content"]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_stdin_json_default_when_alk_subprocess_input_unset(
    tmp_path: Path, monkeypatch
) -> None:
    cli_script = tmp_path / "json_cli.py"
    cli_script.write_text(
        "import json, sys\n"
        "data = json.loads(sys.stdin.read())\n"
        "print(data['new_message']['content'])\n",
        encoding="utf-8",
    )
    server, thread = _start_adapter(
        monkeypatch,
        command=[sys.executable, str(cli_script)],
        input_spec=None,
    )
    try:
        status, body = _post_invoke(server, "legacy json turn")
        assert status == 200
        assert body["content"] == "legacy json turn"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.mark.parametrize(
    "bad_input_spec",
    [
        {"mode": "unknown_mode"},
        {"mode": "temp_file", "arg_index": 0, "filename": "input.txt"},
        {"mode": "temp_file", "arg_index": True, "filename": "input.txt"},
        {"mode": "temp_file", "arg_index": 99, "filename": "input.txt"},
        {"mode": "temp_file", "arg_index": 2, "filename": "../escape.txt"},
        {"mode": "temp_file", "arg_index": 2, "filename": ""},
        {"mode": "argv", "arg_index": 2, "filename": "x.txt"},
        {"mode": "argv", "arg_index": 0},
        {"mode": "argv"},
    ],
)
def test_adapter_fails_closed_on_invalid_input_spec(monkeypatch, bad_input_spec) -> None:
    monkeypatch.setenv("ALK_SUBPROCESS_COMMAND", json.dumps([sys.executable, "main.py"]))
    monkeypatch.setenv("ALK_SUBPROCESS_INPUT", json.dumps(bad_input_spec))
    namespace = {"__name__": "compiled_command_bridge"}
    with pytest.raises(RuntimeError, match="ALK_SUBPROCESS_INPUT"):
        exec(_subprocess_adapter_source(), namespace)


_OTEL_BANNER = (
    "🔭 OpenTelemetry Tracing Details 🔭\n"
    "|  Phoenix Project: travel-agent\n"
    "|  Span Processor: BatchSpanProcessor\n"
    "|  Collector Endpoint: http://localhost:4318/v1/traces\n"
    "|  Transport: HTTP\n"
    "\n"
    "`register` has set this TracerProvider as the global OpenTelemetry default.\n"
    "To disable this behavior, call `register` with `set_global_tracer_provider=False`.\n"
)


def test_subprocess_adapter_rejects_otel_banner_only_stdout_as_500(
    tmp_path: Path, monkeypatch
) -> None:
    cli_script = tmp_path / "otel_only.py"
    cli_script.write_text(
        f"print({ _OTEL_BANNER!r }, end='')\n",
        encoding="utf-8",
    )
    server, thread = _start_adapter(
        monkeypatch,
        command=[sys.executable, str(cli_script)],
        input_spec={"mode": "stdin_text"},
    )
    try:
        status, body = _post_invoke(server, "book a flight")
        assert status == 500
        assert "OpenTelemetry" in str(body)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.mark.parametrize(
    "reply_tail",
    [
        "Here are three flight options for Paris.",
        "| Flight | Price |\n| --- | --- |\n| AF101 | $420 |",
    ],
)
def test_subprocess_adapter_allows_otel_banner_followed_by_real_reply_or_markdown_table(
    tmp_path: Path, monkeypatch, reply_tail: str
) -> None:
    cli_script = tmp_path / "otel_plus_reply.py"
    cli_script.write_text(
        f"print({(_OTEL_BANNER + chr(10) + reply_tail)!r})\n",
        encoding="utf-8",
    )
    server, thread = _start_adapter(
        monkeypatch,
        command=[sys.executable, str(cli_script)],
        input_spec={"mode": "stdin_text"},
    )
    try:
        status, body = _post_invoke(server, "book a flight")
        assert status == 200
        assert reply_tail in body["content"]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


_FI_BANNER = (
    "\U0001F52D OpenTelemetry Tracing Details \U0001F52D\n"
    "|  FI Project: travel\n"
    "|  FI Project Type: observe\n"
    "|  Span Processor: BatchSpanProcessor\n"
    "|  Transport Headers: {}\n"
    "|  \n"
    "|  \n"
    "|  `register` has set this TracerProvider as the global OpenTelemetry default.\n"
    "|  To disable this behavior, call `register` with `set_global_tracer_provider=False`.\n"
    "\n"
)
_PHOENIX_BANNER = (
    "\U0001F52D OpenTelemetry Tracing Details \U0001F52D\n"
    "|  Phoenix Project: travel\n"
    "|  Span Processor: SimpleSpanProcessor\n"
    "|  \n"
    "|  Using a default SpanProcessor. `add_span_processor` will overwrite this default.\n"
    "\n"
)
_WINDOWS_BANNER = "OpenTelemetry Tracing Details\r\n|  FI Project: travel\r\n|  \r\n\r\n"
_TABLE_REPLY = "| Flight | Status |\n|---|---|\n|  UA-412 | delayed |"


def _reply_to_stdout(tmp_path: Path, monkeypatch, stdout: str) -> tuple[int, dict]:
    script = tmp_path / "agent.py"
    script.write_text(
        f"import sys\nsys.stdout.buffer.write({stdout.encode('utf-8')!r})\n", encoding="utf-8"
    )
    server, thread = _start_adapter(monkeypatch, command=[sys.executable, str(script)])
    try:
        return _post_invoke(server, "where is my flight")
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.mark.parametrize(
    ("stdout", "reply"),
    [
        (_FI_BANNER + "Your flight is delayed.\n", "Your flight is delayed."),
        (_PHOENIX_BANNER + "Your flight is delayed.\n", "Your flight is delayed."),
        (_WINDOWS_BANNER + "Your flight is delayed.\n", "Your flight is delayed."),
        (_FI_BANNER + _FI_BANNER + "Your flight is delayed.\n", "Your flight is delayed."),
        ("Checking.\n" + _FI_BANNER + "Delayed.\n", "Checking.\n\nDelayed."),
        (_OTEL_BANNER + "\nYour flight is delayed.\n", "Your flight is delayed."),
        (_FI_BANNER + _TABLE_REPLY + "\n", _TABLE_REPLY),
        (_PHOENIX_BANNER + _TABLE_REPLY + "\n", _TABLE_REPLY),
        (_TABLE_REPLY + "\n", _TABLE_REPLY),
        (
            "OpenTelemetry Tracing Details are in the docs.\n|  See page 4 |\nAnything else?\n",
            "OpenTelemetry Tracing Details are in the docs.\n|  See page 4 |\nAnything else?",
        ),
    ],
    ids=[
        "traceai",
        "phoenix",
        "windows",
        "printed-twice",
        "text-before",
        "last-lines-without-bars",
        "table-after",
        "table-after-phoenix",
        "table-only",
        "agent-names-the-title",
    ],
)
def test_tracing_banner_is_not_part_of_the_reply(
    tmp_path: Path, monkeypatch, stdout: str, reply: str
) -> None:
    status, body = _reply_to_stdout(tmp_path, monkeypatch, stdout)

    assert (status, body["content"]) == (200, reply)


def test_a_banner_printed_twice_and_nothing_else_fails_the_turn(
    tmp_path: Path, monkeypatch
) -> None:
    status, body = _reply_to_stdout(tmp_path, monkeypatch, _FI_BANNER + _FI_BANNER)

    assert (status, body["content"]) == (500, "")
    assert "only an OpenTelemetry tracing startup banner" in body["error"]


@pytest.mark.parametrize(
    "stdout",
    [
        "Yes",
        "OK",
        "42",
        "Done.",
        "Your email address:",
        "Next ›",
        "Question:",
        "Agent:",
        "$",
    ],
)
def test_subprocess_adapter_returns_clarifying_questions_and_short_replies(
    tmp_path: Path, monkeypatch, stdout: str
) -> None:
    status, body = _reply_to_stdout(tmp_path, monkeypatch, stdout)

    assert status == 200
    assert body["content"] == stdout.strip()


@pytest.mark.parametrize(
    "stdout",
    [
        # Exact Bug #26 ACP stdio JSON-RPC -32600 payload
        '{"jsonrpc":"2.0","id":null,"error":{"code":-32600,"message":"Invalid request","data":"first ACP message must be an initialize request"}}',
        # npm start banner followed by JSON-RPC error
        '> claude-agent-acp@0.1.0 start\n> node dist/index.js\n{"jsonrpc":"2.0","id":null,"error":{"code":-32600,"message":"Invalid request"}}',
        # JSON-RPC 2.0 batch error array
        '[{"jsonrpc":"2.0","id":1,"error":{"code":-32601,"message":"Method not found"}}]',
        # NDJSON error-only stream
        '{"jsonrpc":"2.0","method":"notifications/progress","params":{}}\n{"jsonrpc":"2.0","id":null,"error":{"code":-32700,"message":"Parse error"}}',
    ],
    ids=["acp-32600", "npm-banner-plus-jsonrpc", "batch-array", "ndjson-error"],
)
def test_bug26_subprocess_adapter_rejects_raw_jsonrpc_error_envelopes(
    tmp_path: Path, monkeypatch, stdout: str
) -> None:
    status, body = _reply_to_stdout(tmp_path, monkeypatch, stdout)

    assert status == 500
    assert body["content"] == ""
    assert "JSON-RPC 2.0 error envelope" in body["error"]


@pytest.mark.parametrize(
    "stdout",
    [
        # Coding assistant explaining JSON-RPC in prose must NEVER be rejected
        'Here is an example JSON-RPC error:\n{"jsonrpc":"2.0","id":null,"error":{"code":-32600,"message":"Invalid request"}}',
        # Valid JSON-RPC result payload (not an error)
        '{"jsonrpc":"2.0","id":1,"result":{"text":"hello"}}',
        # Non-JSON-RPC JSON object
        '{"status":"ok","error":{"code":400,"message":"bad input"}}',
    ],
    ids=["prose-quoting-jsonrpc", "jsonrpc-result", "non-jsonrpc-json"],
)
def test_bug26_subprocess_adapter_allows_non_protocol_error_outputs(
    tmp_path: Path, monkeypatch, stdout: str
) -> None:
    status, body = _reply_to_stdout(tmp_path, monkeypatch, stdout)

    assert status == 200
    assert body["content"] == stdout.strip()


def test_bug26_jsonrpc_detector_parity_between_adapter_and_chat_readiness(
    monkeypatch,
) -> None:
    from fi.alk.harness import chat_readiness

    monkeypatch.setenv("ALK_SUBPROCESS_COMMAND", json.dumps(["true"]))
    monkeypatch.delenv("ALK_SUBPROCESS_INPUT", raising=False)
    ns: dict = {"__name__": "compiled_command_bridge"}
    exec(_subprocess_adapter_source(), ns)
    adapter_detect = ns["_jsonrpc_error_detail"]

    corpus = [
        '{"jsonrpc":"2.0","id":null,"error":{"code":-32600,"message":"Invalid request","data":"first ACP message must be an initialize request"}}',
        '> pkg@1.0.0 start\n> node index.js\n{"jsonrpc":"2.0","id":1,"error":{"code":-32601,"message":"Method not found"}}',
        '\x1b[31m{"jsonrpc":"2.0","id":null,"error":{"code":-32600,"message":"Invalid request"}}\x1b[0m',
        '{"jsonrpc":"2.0","id":1,"error":{"code":true,"message":"boolean code is not an int"}}',
        '[{"jsonrpc":"2.0","id":1,"error":{"code":-32602,"message":"Invalid params"}}]',
        '[{"jsonrpc":"2.0","id":1,"result":{"ok":true}},{"jsonrpc":"2.0","id":2,"error":{"code":-32600,"message":"Invalid request"}}]',
        '{"jsonrpc":"2.0","method":"log","params":{}}\n{"jsonrpc":"2.0","id":1,"error":{"code":-32603,"message":"Internal error"}}',
        '{"jsonrpc":"2.0","id":1,"result":{"ok":true}}\n{"jsonrpc":"2.0","id":2,"error":{"code":-32600,"message":"Invalid request"}}',
        '{"jsonrpc":"2.0","id":1,"result":{"ok":true}}',
        'Here is a JSON-RPC example: {"jsonrpc":"2.0","id":null,"error":{"code":-32600,"message":"Invalid request"}}',
        'plain text answer',
        '',
    ]
    for sample in corpus:
        assert adapter_detect(sample) == chat_readiness._jsonrpc_error_detail(sample)
