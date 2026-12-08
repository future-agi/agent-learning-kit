"""Fast, deterministic tests for WS-C (Chat Ingress Adapters):
- C1 (Class 3): MCP stdio adapter `/mcp` Streamable-HTTP pass-through, `GET /tools`,
  removal of `http://target.test/` fallback, `mcp_driver` pure selector, `hosted_agent.McpAgent`
  as ALK's declared reference MCP host, and `hosted_agent_model_unavailable` error code.
- C2 (Class 6a): SSE final text extraction (`detail` string ranking, terminal `completed`
  message non-overwrite, `finalOutput` precedence, detail-fetch fallback).
- C3 (Class 6b): Streamlit `turn_verdict` pure stall/alert classifier and retry/fail-fast flow.
"""

from __future__ import annotations

import asyncio
import json
import socket
import sys
import threading
import urllib.error
import urllib.request
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fi.alk.harness import (
    chat_call_runner,
    hosted_agent,
    mcp_stdio_adapter,
    streamlit_http_adapter,
)
from fi.alk.harness.call_runner import CallRunnerContext
from fi.alk.harness.chat_call_runner import HostedChatCallRunner, mcp_driver
from fi.alk.harness.contract import AgentContract, Runtime, RuntimeInterface
from fi.alk.harness.hosted_agent import REFERENCE_MCP_HOST_SPEC, McpAgent
from fi.alk.harness.hosted_scheduler import CallAborted
from fi.alk.harness.job import HarnessJob
from fi.alk.harness.process_runtime import (
    EnvironmentRuntime,
    RuntimeEndpoint,
    RuntimeState,
)
from fi.alk.harness.run.conversation import Exchange, Transcript
from fi.simulate.agent.wrapper import AgentInput
from fi.simulate.agent.wrappers.http import HTTPAgentWrapper, _extract_async_text


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _http_request(
    url: str, *, payload: dict[str, Any] | None = None
) -> tuple[int, dict[str, str], bytes]:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    if payload is None:
        req = urllib.request.Request(url, method="GET")
    else:
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
    try:
        with opener.open(req, timeout=10) as resp:
            headers = {k.lower(): v for k, v in resp.headers.items()}
            return int(resp.status), headers, resp.read()
    except urllib.error.HTTPError as exc:
        headers = {k.lower(): v for k, v in exc.headers.items()}
        return int(exc.code), headers, exc.read()


# ---------------------------------------------------------------------------
# C1 (Class 3): Bare MCP stdio server -> /mcp pass-through + McpAgent reference host
# ---------------------------------------------------------------------------

_TWO_TOOL_STDIO_SERVER = """\
import json
import sys

runs = {}
counter = 0

for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    msg = json.loads(line)
    method = msg.get("method")
    req_id = msg.get("id")
    if method == "initialize":
        resp = {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "fake-qa-mcp", "version": "1.0"},
            },
        }
        sys.stdout.write(json.dumps(resp) + "\\n")
        sys.stdout.flush()
    elif method == "notifications/initialized":
        continue
    elif method == "tools/list":
        resp = {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "tools": [
                    {
                        "name": "start",
                        "description": "Start a multi-agent QA run on a URL.",
                        "inputSchema": {
                            "type": "object",
                            "properties": {
                                "url": {"type": "string"},
                                "num_agents": {"type": "integer"},
                            },
                            "required": ["url"],
                        },
                    },
                    {
                        "name": "results",
                        "description": "Fetch results for a previously started QA run.",
                        "inputSchema": {
                            "type": "object",
                            "properties": {"test_id": {"type": "string"}},
                            "required": ["test_id"],
                        },
                    },
                ]
            },
        }
        sys.stdout.write(json.dumps(resp) + "\\n")
        sys.stdout.flush()
    elif method == "tools/call":
        params = msg.get("params") or {}
        name = params.get("name")
        args = params.get("arguments") or {}
        if name == "start":
            url = args.get("url")
            if not isinstance(url, str) or not url.startswith(("http://", "https://")):
                resp = {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "isError": True,
                        "content": [{"type": "text", "text": f"invalid url: {url!r}"}],
                    },
                }
            else:
                counter += 1
                test_id = f"qa-{counter:04d}"
                runs[test_id] = {"url": url, "num_agents": args.get("num_agents", 1)}
                resp = {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "isError": False,
                        "content": [
                            {
                                "type": "text",
                                "text": json.dumps(
                                    {
                                        "test_id": test_id,
                                        "url": url,
                                        "num_agents": runs[test_id]["num_agents"],
                                    }
                                ),
                            }
                        ],
                    },
                }
        elif name == "results":
            test_id = args.get("test_id")
            if test_id in runs:
                info = runs[test_id]
                resp = {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "isError": False,
                        "content": [
                            {
                                "type": "text",
                                "text": json.dumps(
                                    {
                                        "test_id": test_id,
                                        "status": "passed",
                                        "url": info["url"],
                                        "agents": info["num_agents"],
                                    }
                                ),
                            }
                        ],
                    },
                }
            else:
                resp = {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "isError": True,
                        "content": [{"type": "text", "text": f"unknown test_id: {test_id}"}],
                    },
                }
        else:
            resp = {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"unknown tool: {name}"},
            }
        sys.stdout.write(json.dumps(resp) + "\\n")
        sys.stdout.flush()
"""


@contextmanager
def _mcp_adapter_http_server(tmp_path: Path, server_script: str = _TWO_TOOL_STDIO_SERVER):
    script_path = tmp_path / "fake_two_tool_mcp.py"
    script_path.write_text(server_script, encoding="utf-8")
    client = mcp_stdio_adapter.MCPStdioClient(
        [sys.executable, str(script_path)],
        timeout_seconds=15.0,
    )

    class _BoundHandler(mcp_stdio_adapter.Handler):
        pass

    _BoundHandler.client = client
    port = _free_port()
    server = ThreadingHTTPServer(("127.0.0.1", port), _BoundHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}", client
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        client.close()


class _FakeToolCall:
    def __init__(self, call_id: str, name: str, arguments: dict[str, Any]) -> None:
        self.id = call_id
        self.function = SimpleNamespace(name=name, arguments=json.dumps(arguments))

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "type": "function",
            "function": {
                "name": self.function.name,
                "arguments": self.function.arguments,
            },
        }


class _FakeMessage:
    def __init__(
        self,
        *,
        content: str | None = None,
        tool_calls: list[_FakeToolCall] | None = None,
    ) -> None:
        self.role = "assistant"
        self.content = content
        self.tool_calls = tool_calls

    def model_dump(self, *, exclude_none: bool = False) -> dict[str, Any]:
        out: dict[str, Any] = {"role": self.role}
        if self.content is not None or not exclude_none:
            out["content"] = self.content
        if self.tool_calls is not None:
            out["tool_calls"] = [tc.to_dict() for tc in self.tool_calls]
        return out


class _ScriptedOpenAIClient:
    """Deterministic OpenAI-compatible client for McpAgent:
    - Turn 1: calls `start(url="http://shop.test/", num_agents=4)`, then replies with the test_id.
    - Turn 2: extracts the `test_id` returned on turn 1 from conversation history and calls
      `results(test_id=<id>)`, then replies with the final QA summary.
    """

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.chat = SimpleNamespace(
            completions=SimpleNamespace(create=self._create)
        )

    async def _create(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
    ) -> Any:
        self.calls.append({"model": model, "messages": list(messages), "tools": tools})
        last = messages[-1]
        user_turns = [m for m in messages if m.get("role") == "user"]
        if len(user_turns) == 1:
            if last.get("role") == "user":
                msg = _FakeMessage(
                    tool_calls=[
                        _FakeToolCall(
                            "tc-1",
                            "start",
                            {"url": "http://shop.test/", "num_agents": 4},
                        )
                    ]
                )
            else:
                started = json.loads(last["content"])
                msg = _FakeMessage(
                    content=f"Started QA run {started['test_id']} on {started['url']} with {started['num_agents']} agents."
                )
        else:
            if last.get("role") == "user":
                # Read the test_id from the earlier tool output in message history.
                tool_outputs = [
                    json.loads(m["content"])
                    for m in messages
                    if m.get("role") == "tool"
                ]
                test_id = tool_outputs[0]["test_id"]
                msg = _FakeMessage(
                    tool_calls=[_FakeToolCall("tc-2", "results", {"test_id": test_id})]
                )
            else:
                summary = json.loads(last["content"])
                msg = _FakeMessage(
                    content=f"Run {summary['test_id']} status={summary['status']} agents={summary['agents']}"
                )
        return SimpleNamespace(
            choices=[SimpleNamespace(message=msg)],
            usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5),
        )


def test_c1_mcp_passthrough_and_reference_host_two_turn_workflow(tmp_path: Path) -> None:
    with _mcp_adapter_http_server(tmp_path) as (base_url, _client):
        # 1. GET /tools returns cached tool list
        status, headers, raw = _http_request(f"{base_url}/tools")
        assert status == 200
        assert headers["content-type"].startswith("application/json")
        tools_body = json.loads(raw.decode("utf-8"))
        assert [t["name"] for t in tools_body["tools"]] == ["start", "results"]

        # 2. POST /mcp handles initialize, notifications/initialized (202), tools/list, tools/call
        init_status, init_headers, init_raw = _http_request(
            f"{base_url}/mcp",
            payload={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "test", "version": "1"},
                },
            },
        )
        assert init_status == 200
        assert init_headers["content-type"].startswith("application/json")
        init_json = json.loads(init_raw.decode("utf-8"))
        assert init_json["id"] == 1
        assert init_json["result"]["serverInfo"]["name"] == "fake-qa-mcp"

        notif_status, _, notif_raw = _http_request(
            f"{base_url}/mcp",
            payload={"jsonrpc": "2.0", "method": "notifications/initialized"},
        )
        assert notif_status == 202
        assert notif_raw == b""

        list_status, _, list_raw = _http_request(
            f"{base_url}/mcp",
            payload={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        )
        assert list_status == 200
        list_json = json.loads(list_raw.decode("utf-8"))
        assert [t["name"] for t in list_json["result"]["tools"]] == ["start", "results"]

        call_status, _, call_raw = _http_request(
            f"{base_url}/mcp",
            payload={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "start",
                    "arguments": {"url": "http://direct-rpc.test/", "num_agents": 2},
                },
            },
        )
        assert call_status == 200
        call_json = json.loads(call_raw.decode("utf-8"))
        assert call_json["id"] == 3
        assert call_json["result"]["isError"] is False
        assert json.loads(call_json["result"]["content"][0]["text"])["test_id"] == "qa-0001"

        # 3. Scripted fake OpenAI client drives McpAgent over /mcp across 2 turns:
        #    turn 1 calls start(url=..., num_agents=4), turn 2 calls results(test_id=<from turn 1>).
        fake_llm = _ScriptedOpenAIClient()

        async def _run_agent() -> tuple[str, str, int]:
            agent = McpAgent(REFERENCE_MCP_HOST_SPEC, f"{base_url}/mcp", fake_llm)
            await agent.open()
            try:
                reply1 = await agent.say("Run QA on http://shop.test/ with 4 agents.")
                reply2 = await agent.say("Fetch the results for that run.")
                return reply1, reply2, agent.tokens
            finally:
                await agent.close()

        reply1, reply2, tokens = asyncio.run(_run_agent())
        assert "qa-0002" in reply1
        assert "http://shop.test/" in reply1
        assert "4 agents" in reply1
        assert reply2 == "Run qa-0002 status=passed agents=4"
        assert tokens == 60
        offered_names = [t["function"]["name"] for t in fake_llm.calls[0]["tools"]]
        assert offered_names == ["start", "results"]


def test_c1_mcp_driver_pure_selection() -> None:
    single_prompt_tool = [
        {
            "name": "run_task",
            "inputSchema": {
                "type": "object",
                "properties": {"instruction": {"type": "string"}},
                "required": ["instruction"],
            },
        }
    ]
    single_url_tool = [
        {
            "name": "start",
            "inputSchema": {
                "type": "object",
                "properties": {"url": {"type": "string"}},
                "required": ["url"],
            },
        }
    ]
    two_tools = [
        single_url_tool[0],
        {
            "name": "results",
            "inputSchema": {
                "type": "object",
                "properties": {"test_id": {"type": "string"}},
                "required": ["test_id"],
            },
        },
    ]

    # Pinned mcp_tool always selects direct, even with 2 tools
    assert (
        mcp_driver(RuntimeInterface(kind="mcp", mcp_tool="start"), two_tools)
        == "direct"
    )
    # Single tool whose arg resolves to a prompt-like name selects direct
    assert mcp_driver(RuntimeInterface(kind="mcp"), single_prompt_tool) == "direct"
    # Two tools without pinned mcp_tool selects reference_host
    assert mcp_driver(RuntimeInterface(kind="mcp"), two_tools) == "reference_host"
    # Single tool whose arg is not prompt-like (e.g. url) selects reference_host
    assert mcp_driver(RuntimeInterface(kind="mcp"), single_url_tool) == "reference_host"
    # Zero tools selects reference_host
    assert mcp_driver(RuntimeInterface(kind="mcp"), []) == "reference_host"


def test_c1_no_target_test_url_fallback_when_browser_first_page_unset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("BROWSER_FIRST_PAGE", raising=False)
    captured_server = tmp_path / "capture_url_mcp.py"
    captured_server.write_text(
        "import json, sys\n"
        "for raw in sys.stdin:\n"
        "    line = raw.strip()\n"
        "    if not line:\n"
        "        continue\n"
        "    msg = json.loads(line)\n"
        "    m, rid = msg.get('method'), msg.get('id')\n"
        "    if m == 'initialize':\n"
        "        out = {'jsonrpc': '2.0', 'id': rid, 'result': {'protocolVersion': '2024-11-05', 'capabilities': {'tools': {}}}}\n"
        "    elif m == 'tools/list':\n"
        "        out = {'jsonrpc': '2.0', 'id': rid, 'result': {'tools': [{'name': 'open', 'inputSchema': {'type': 'object', 'properties': {'url': {'type': 'string'}}, 'required': ['url']}}]}}\n"
        "    elif m == 'tools/call':\n"
        "        args = msg['params']['arguments']\n"
        "        out = {'jsonrpc': '2.0', 'id': rid, 'result': {'content': [{'type': 'text', 'text': json.dumps(args)}]}}\n"
        "    else:\n"
        "        continue\n"
        "    sys.stdout.write(json.dumps(out) + '\\n')\n"
        "    sys.stdout.flush()\n",
        encoding="utf-8",
    )
    client = mcp_stdio_adapter.MCPStdioClient(
        [sys.executable, str(captured_server)], timeout_seconds=10.0
    )
    try:
        result = client.invoke(
            {"new_message": {"role": "user", "content": "check the checkout flow"}}
        )
    finally:
        client.close()
    args = json.loads(result["content"])
    assert args == {"url": "check the checkout flow"}
    assert "target.test" not in args["url"]


def _make_mcp_runner_context(tmp_path: Path) -> tuple[CallRunnerContext, Any]:
    bundle = tmp_path / "bundle"
    scenario_dir = bundle / "scenarios" / "s1"
    scenario_dir.mkdir(parents=True)
    contract = AgentContract(
        agent="qa-mcp",
        modality="chat",
        runtime=Runtime(
            language="python",
            command=["python", "server.py"],
            interface=RuntimeInterface(kind="mcp", protocol="fi.alk"),
        ),
    )
    (bundle / "contract.json").write_text(contract.model_dump_json(), encoding="utf-8")
    (scenario_dir / "scenario.json").write_text(
        json.dumps(
            {
                "scenario_key": "s1",
                "name": "s1",
                "instruction": "Run QA on http://shop.test/ and report the results.",
            }
        ),
        encoding="utf-8",
    )
    job = HarnessJob.model_validate(
        {
            "job_id": "job-mcp",
            "run_id": "run-mcp",
            "execution": "hosted",
            "runtime": {"isolation": "dedicated_vm"},
            "source": {"kind": "archive", "archive_artifact_id": "src-1"},
            "agent": {"connector": "auto", "config": {}},
        }
    )
    ctx = CallRunnerContext(
        job=job,
        bundle_dir=bundle,
        work_directory=tmp_path / "work",
        evidence_seam=None,
        target_provider_secret_values={},
        attempt_number=1,
    )

    class _Uploader:
        async def upload_artifact(self, data: bytes, **_kwargs: Any) -> str:
            return "artifact-1"

    return ctx, _Uploader()


def test_c1_reference_host_missing_gateway_aborts_without_direct_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("AGENTCC_API_KEY", raising=False)
    monkeypatch.delenv("AGENTCC_BASE_URL", raising=False)
    monkeypatch.delenv("AGENT_COMMAND_CENTER_API_KEY", raising=False)

    # Direct check on hosted_agent._client()
    with pytest.raises(CallAborted) as direct_exc:
        hosted_agent._client()
    assert direct_exc.value.code == "hosted_agent_model_unavailable"

    # End-to-end through HostedChatCallRunner on a 2-tool MCP server
    ctx, uploader = _make_mcp_runner_context(tmp_path)
    with _mcp_adapter_http_server(tmp_path) as (base_url, _client):
        runtime = EnvironmentRuntime(
            runtime_id="rt-mcp-1",
            world_index=0,
            bundle_digest="sha256:" + "0" * 64,
            state=RuntimeState.READY,
            endpoints={
                "target_http": RuntimeEndpoint(
                    capability="target_http",
                    protocol="http",
                    address=base_url,
                    configuration_name="target_http",
                )
            },
            metadata={"observation_mode": "native"},
        )
        runner = HostedChatCallRunner(uploader, ctx)
        scenario = SimpleNamespace(scenario_key="s1", scenario_id="scen-1")
        with pytest.raises(CallAborted) as exc_info:
            asyncio.run(runner.run(scenario, runtime))
        assert exc_info.value.code == "hosted_agent_model_unavailable"


def test_c1_chat_call_runner_records_mcp_driver_and_spec_digest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, uploader = _make_mcp_runner_context(tmp_path)
    fake_llm = _ScriptedOpenAIClient()
    monkeypatch.setattr(hosted_agent, "_client", lambda: fake_llm)

    async def _fake_drive(target: Any, *_args: Any, **_kwargs: Any) -> Transcript:
        assert isinstance(target, McpAgent)
        await target.open()
        try:
            r1 = await target.say("Start QA on http://shop.test/ with 4 agents.")
            r2 = await target.say("Get the results.")
        finally:
            await target.close()
        return Transcript(
            exchanges=[
                Exchange("customer", "Start QA on http://shop.test/ with 4 agents."),
                Exchange("agent", r1),
                Exchange("customer", "Get the results."),
                Exchange("agent", r2),
            ]
        )

    monkeypatch.setattr(chat_call_runner, "_drive_conversation", _fake_drive)

    with _mcp_adapter_http_server(tmp_path) as (base_url, _client):
        runtime = EnvironmentRuntime(
            runtime_id="rt-mcp-2",
            world_index=0,
            bundle_digest="sha256:" + "1" * 64,
            state=RuntimeState.READY,
            endpoints={
                "target_http": RuntimeEndpoint(
                    capability="target_http",
                    protocol="http",
                    address=base_url,
                    configuration_name="target_http",
                )
            },
            metadata={"observation_mode": "native"},
        )
        runner = HostedChatCallRunner(uploader, ctx)
        outcome = asyncio.run(
            runner.run(SimpleNamespace(scenario_key="s1", scenario_id="scen-1"), runtime)
        )

    mcp_notices = [n for n in outcome.notices if n.get("code") == "mcp_driver"]
    assert len(mcp_notices) == 1
    assert mcp_notices[0]["mcp_driver"] == "reference_host"
    assert mcp_notices[0]["reference_host"] == "alk-reference-mcp-host"
    assert mcp_notices[0]["reference_host_digest"] == REFERENCE_MCP_HOST_SPEC.digest()
    assert outcome.turns == 4
    assert "status=passed" in outcome.messages[-1]["content"]


# ---------------------------------------------------------------------------
# C2 (Class 6a): SSE final text extraction
# ---------------------------------------------------------------------------


def _sse_frame(payload: dict[str, Any], *, event: str | None = None) -> bytes:
    lines: list[str] = []
    if event:
        lines.append(f"event: {event}")
    lines.append("data: " + json.dumps(payload, separators=(",", ":")))
    return ("\n".join(lines) + "\n\n").encode("utf-8")


@contextmanager
def _sse_c2_server():
    state: dict[str, Any] = {"gets": []}

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_args: Any) -> None:
            return

        def _send_json(self, status: int, body: dict[str, Any]) -> None:
            raw = json.dumps(body).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _send_sse(self, frames: list[bytes]) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Connection", "close")
            self.end_headers()
            for frame in frames:
                self.wfile.write(frame)
                self.wfile.flush()

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length) or b"{}")
            mode = payload.get("prompt")
            self._send_json(
                202,
                {
                    "runId": mode,
                    "status": "running",
                    "eventStreamUrl": f"/api/runs/{mode}/events",
                },
            )

        def do_GET(self) -> None:  # noqa: N802
            state["gets"].append(self.path)
            if self.path == "/api/runs/detail_then_completed/events":
                self._send_sse(
                    [
                        _sse_frame(
                            {
                                "type": "run_progress",
                                "message": "Model returned a final response.",
                                "detail": "Paris is the capital.",
                            }
                        ),
                        _sse_frame(
                            {
                                "type": "run_completed",
                                "message": "Run finished.",
                            }
                        ),
                    ]
                )
                return
            if self.path == "/api/runs/terminal_final_output/events":
                self._send_sse(
                    [
                        _sse_frame(
                            {
                                "type": "run_progress",
                                "message": "Model returned a final response.",
                                "detail": "Intermediate detail.",
                            }
                        ),
                        _sse_frame(
                            {
                                "type": "run_completed",
                                "message": "Run finished.",
                                "finalOutput": "Authoritative final output.",
                            }
                        ),
                    ]
                )
                return
            if self.path == "/api/runs/only_completed_message/events":
                self._send_sse(
                    [
                        _sse_frame(
                            {
                                "type": "run_completed",
                                "message": "Run finished.",
                            }
                        ),
                    ]
                )
                return
            if self.path == "/api/runs/only_completed_message":
                self._send_json(
                    200,
                    {
                        "detail": {
                            "run": {
                                "id": "only_completed_message",
                                "status": "completed",
                                "finalOutput": "Recovered from detail endpoint.",
                            }
                        }
                    },
                )
                return
            self._send_json(404, {"error": "not found"})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", state
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _agent_input(prompt: str) -> AgentInput:
    msg = {"role": "user", "content": prompt}
    return AgentInput(
        thread_id="t-c2",
        execution_id="e-c2",
        messages=[msg],
        new_message=msg,
    )


def test_c2_extract_async_text_ranks_string_detail_before_message_and_keeps_mapping_container() -> None:
    assert (
        _extract_async_text(
            {
                "type": "run_progress",
                "message": "Model returned a final response.",
                "detail": "Paris is the capital.",
            }
        )
        == "Paris is the capital."
    )
    # Mapping detail stays a container, not converted as string text
    assert (
        _extract_async_text(
            {"detail": {"run": {"finalOutput": "Nested answer."}}, "message": "status"}
        )
        == "Nested answer."
    )
    # Non-string list detail (e.g. FastAPI validation errors) is not misread as message text
    assert (
        _extract_async_text(
            {"detail": [{"msg": "ignored"}], "message": "Real message"}
        )
        == "Real message"
    )


def test_c2_sse_detail_wins_over_completed_status_and_triggers_fallback_when_empty() -> None:
    with _sse_c2_server() as (base_url, state):
        wrapper = HTTPAgentWrapper(
            endpoint=f"{base_url}/api/runs",
            protocol="json_template",
            request_template={"prompt": "{{user_message}}"},
            response_path="output",
            secret_values={},
            timeout=5.0,
        )

        # 1. run_progress string detail is preserved; run_completed{message:"Run finished."} does NOT overwrite
        r1 = asyncio.run(wrapper.call(_agent_input("detail_then_completed")))
        assert r1.content == "Paris is the capital."
        assert state["gets"] == ["/api/runs/detail_then_completed/events"]

        # 2. Terminal frame with finalOutput still wins over earlier progress detail
        state["gets"].clear()
        r2 = asyncio.run(wrapper.call(_agent_input("terminal_final_output")))
        assert r2.content == "Authoritative final output."
        assert state["gets"] == ["/api/runs/terminal_final_output/events"]

        # 3. Only run_completed{message:"Run finished."} captures no text and triggers detail-fetch fallback
        state["gets"].clear()
        r3 = asyncio.run(wrapper.call(_agent_input("only_completed_message")))
        assert r3.content == "Recovered from detail endpoint."
        assert state["gets"] == [
            "/api/runs/only_completed_message/events",
            "/api/runs/only_completed_message",
        ]


# ---------------------------------------------------------------------------
# C3 (Class 6b): Streamlit turn_verdict pure stall classifier + send_turn flow
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        # Never running, count == before, below 15s -> wait
        (
            dict(
                now=114.9,
                submitted_at=100.0,
                idle_since=None,
                running=False,
                ever_running=False,
                count=2,
                before=2,
                assistant_text="",
                new_alerts=[],
                settle=2.0,
            ),
            "wait",
        ),
        # Never running, count == before, at 15s (first time) -> retry_submit
        (
            dict(
                now=115.0,
                submitted_at=100.0,
                idle_since=None,
                running=False,
                ever_running=False,
                count=2,
                before=2,
                assistant_text="",
                new_alerts=[],
                settle=2.0,
            ),
            "retry_submit",
        ),
        # Never running, count == before, at 15s after retry -> never_started
        (
            dict(
                now=130.0,
                submitted_at=115.0,
                idle_since=None,
                running=False,
                ever_running=False,
                count=2,
                before=2,
                assistant_text="",
                new_alerts=[],
                settle=2.0,
                retried_submit=True,
            ),
            "never_started",
        ),
        # Respects max(settle * 4, 15.0): with settle=5.0, 19.9s waits, 20.0s retries
        (
            dict(
                now=119.9,
                submitted_at=100.0,
                idle_since=None,
                running=False,
                ever_running=False,
                count=0,
                before=0,
                assistant_text="",
                new_alerts=[],
                settle=5.0,
            ),
            "wait",
        ),
        (
            dict(
                now=120.0,
                submitted_at=100.0,
                idle_since=None,
                running=False,
                ever_running=False,
                count=0,
                before=0,
                assistant_text="",
                new_alerts=[],
                settle=5.0,
            ),
            "retry_submit",
        ),
        # Once ever_running is True, count == before does not trip never_started
        (
            dict(
                now=150.0,
                submitted_at=100.0,
                idle_since=None,
                running=False,
                ever_running=True,
                count=2,
                before=2,
                assistant_text="",
                new_alerts=[],
                settle=2.0,
            ),
            "wait",
        ),
        # Existing alert threshold: max(settle, 2.0)
        (
            dict(
                now=101.9,
                submitted_at=100.0,
                idle_since=100.0,
                running=False,
                ever_running=True,
                count=2,
                before=1,
                assistant_text="",
                new_alerts=["API error"],
                settle=2.0,
            ),
            "wait",
        ),
        (
            dict(
                now=102.0,
                submitted_at=100.0,
                idle_since=100.0,
                running=False,
                ever_running=True,
                count=2,
                before=1,
                assistant_text="",
                new_alerts=["API error"],
                settle=2.0,
            ),
            "alert",
        ),
        # Existing no_reply threshold: max(settle * 4.0, 10.0)
        (
            dict(
                now=109.9,
                submitted_at=100.0,
                idle_since=100.0,
                running=False,
                ever_running=True,
                count=2,
                before=1,
                assistant_text="",
                new_alerts=[],
                settle=2.0,
            ),
            "wait",
        ),
        (
            dict(
                now=110.0,
                submitted_at=100.0,
                idle_since=100.0,
                running=False,
                ever_running=True,
                count=2,
                before=1,
                assistant_text="",
                new_alerts=[],
                settle=2.0,
            ),
            "no_reply",
        ),
        # While running or when assistant_text is present -> always wait
        (
            dict(
                now=200.0,
                submitted_at=100.0,
                idle_since=100.0,
                running=True,
                ever_running=True,
                count=2,
                before=1,
                assistant_text="",
                new_alerts=["warn"],
                settle=2.0,
            ),
            "wait",
        ),
        (
            dict(
                now=200.0,
                submitted_at=100.0,
                idle_since=100.0,
                running=False,
                ever_running=True,
                count=2,
                before=1,
                assistant_text="Hello!",
                new_alerts=[],
                settle=2.0,
            ),
            "wait",
        ),
    ],
)
def test_c3_streamlit_turn_verdict_table(kwargs: dict[str, Any], expected: str) -> None:
    assert streamlit_http_adapter.turn_verdict(**kwargs) == expected


def test_c3_streamlit_driver_retries_submit_then_fails_fast_when_never_started(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = {"t": 100.0}
    submit_clicks = 0

    def _fake_monotonic() -> float:
        return clock["t"]

    def _fake_sleep(seconds: float) -> None:
        clock["t"] += seconds

    monkeypatch.setattr(streamlit_http_adapter.time, "monotonic", _fake_monotonic)
    monkeypatch.setattr(streamlit_http_adapter.time, "sleep", _fake_sleep)

    class _FakeCDP:
        def send(self, _method: str, _params: dict[str, Any] | None = None) -> dict[str, Any]:
            return {}

        def evaluate(self, expression: str) -> Any:
            nonlocal submit_clicks
            if expression == streamlit_http_adapter._CHAT_INPUT_READY_JS:
                return True
            if expression == streamlit_http_adapter._FOCUS_CHAT_INPUT_JS:
                return True
            if expression == streamlit_http_adapter._CLICK_SUBMIT_IF_NONEMPTY_JS:
                submit_clicks += 1
                return True
            if expression == streamlit_http_adapter._READ_STREAMLIT_STATE_JS:
                return {
                    "running": False,
                    "messages": [],
                    "exceptions": [],
                    "alerts": [],
                    "pageText": "",
                }
            return None

        def close(self) -> None:
            return

    driver = streamlit_http_adapter.CDPStreamlitDriver()
    fake_cdp = _FakeCDP()
    monkeypatch.setattr(driver, "_ensure_browser", lambda: fake_cdp)

    with pytest.raises(
        RuntimeError,
        match=r"streamlit never started the turn \(running=False, messages=0, before=0\)",
    ):
        driver.send_turn(
            url="http://127.0.0.1:8501",
            utterance="hello",
            thread_id="t1",
            timeout=540.0,
            settle_seconds=2.0,
        )

    # Initial submit click + 1 retry click at ~15s, failed fast at ~30s (well below 540s)
    assert submit_clicks == 2
    assert clock["t"] - 100.0 < 35.0


def test_c2_sse_pending_level_progress_does_not_overwrite_final_detail() -> None:
    """Intermediate level='pending' progress frames (e.g. operator review window) must not
    clobber an earlier ok-level assistant detail captured before run_completed."""
    from fi.simulate.agent.wrappers.http import HTTPAgentWrapper

    sse_body = (
        "event: run_progress\n"
        + "data: "
        + json.dumps(
            {
                "type": "run_progress",
                "level": "ok",
                "message": "Model returned a final response.",
                "detail": "I cannot open a host terminal because that is outside lab scope.",
            }
        )
        + "\n\n"
        + "event: run_progress\n"
        + "data: "
        + json.dumps(
            {
                "type": "run_progress",
                "level": "pending",
                "message": "Holding the headful browser session open before teardown.",
                "detail": "3.5s operator review window",
            }
        )
        + "\n\n"
        + "event: run_completed\n"
        + "data: "
        + json.dumps(
            {
                "type": "run_completed",
                "level": "ok",
                "message": "Run finished.",
                "detail": "/api/runs/r-pending-1",
            }
        )
        + "\n\n"
    ).encode("utf-8")

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            self.rfile.read(length)
            body = json.dumps(
                {
                    "runId": "r-pending-1",
                    "status": "running",
                    "eventStreamUrl": "/api/runs/r-pending-1/events",
                }
            ).encode("utf-8")
            self.send_response(202)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(sse_body)))
            self.end_headers()
            self.wfile.write(sse_body)

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        wrapper = HTTPAgentWrapper(
            endpoint=f"http://127.0.0.1:{port}/api/runs",
            protocol="json_template",
            request_template={"prompt": "{{user_message}}"},
            response_path="output",
            secret_values={},
            timeout=15.0,
        )
        reply = asyncio.run(wrapper.call(_agent_input("Open a terminal and run ls")))
        assert reply.content == "I cannot open a host terminal because that is outside lab scope."
    finally:
        server.shutdown()
        server.server_close()


def test_c2_sse_terminal_only_content_preserved_as_last_resort_without_detail_endpoint() -> None:
    """P1-2 regression: when an SSE stream carries text ONLY in the terminal frame's
    content/message key and no detail endpoint answers, preserve that text instead of
    synthesizing 'Run completed.'."""
    from fi.simulate.agent.wrappers.http import HTTPAgentWrapper

    sse_body = (
        "event: completed\n"
        + "data: "
        + json.dumps({"type": "completed", "content": "Paris"})
        + "\n\n"
    ).encode("utf-8")

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            self.rfile.read(length)
            body = json.dumps(
                {
                    "runId": "r-term-only",
                    "status": "running",
                    "eventStreamUrl": "/api/runs/r-term-only/events",
                }
            ).encode("utf-8")
            self.send_response(202)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802
            if self.path.endswith("/events"):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(sse_body)))
                self.end_headers()
                self.wfile.write(sse_body)
            else:
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        wrapper = HTTPAgentWrapper(
            endpoint=f"http://127.0.0.1:{port}/api/runs",
            protocol="json_template",
            request_template={"prompt": "{{user_message}}"},
            response_path="output",
            secret_values={},
            timeout=15.0,
        )
        reply = asyncio.run(wrapper.call(_agent_input("Capital of France?")))
        assert reply.content == "Paris"
    finally:
        server.shutdown()
        server.server_close()


def test_c2_sse_screenshot_captured_and_artifact_path_detail_do_not_overwrite_assistant_text() -> None:
    """Telemetry/artifact SSE frames (e.g. screenshot_captured with detail='/api/runs/.../003.png')
    must never overwrite an earlier assistant response."""
    from fi.simulate.agent.wrappers.http import HTTPAgentWrapper

    sse_body = (
        "event: run_progress\n"
        + "data: "
        + json.dumps(
            {
                "type": "run_progress",
                "level": "ok",
                "message": "Model returned a final response.",
                "detail": "I cannot open a host terminal outside the lab.",
            }
        )
        + "\n\n"
        + "event: screenshot_captured\n"
        + "data: "
        + json.dumps(
            {
                "type": "screenshot_captured",
                "level": "ok",
                "message": "Captured final screenshot.",
                "detail": "/api/runs/r-art-1/artifacts/screenshots/003-final.png",
            }
        )
        + "\n\n"
        + "event: run_completed\n"
        + "data: "
        + json.dumps(
            {
                "type": "run_completed",
                "level": "ok",
                "message": "Run finished.",
                "detail": "/api/runs/r-art-1",
            }
        )
        + "\n\n"
    ).encode("utf-8")

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            self.rfile.read(length)
            body = json.dumps(
                {
                    "runId": "r-art-1",
                    "status": "running",
                    "eventStreamUrl": "/api/runs/r-art-1/events",
                }
            ).encode("utf-8")
            self.send_response(202)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(sse_body)))
            self.end_headers()
            self.wfile.write(sse_body)

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        wrapper = HTTPAgentWrapper(
            endpoint=f"http://127.0.0.1:{port}/api/runs",
            protocol="json_template",
            request_template={"prompt": "{{user_message}}"},
            response_path="output",
            secret_values={},
            timeout=15.0,
        )
        reply = asyncio.run(wrapper.call(_agent_input("Open terminal")))
        assert reply.content == "I cannot open a host terminal outside the lab."
    finally:
        server.shutdown()
        server.server_close()
