"""Regression tests for strict JSON-RPC 2.0 error-envelope rejection in subprocess_http_adapter."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from fi.alk.harness.bundle_author_v2 import _subprocess_adapter_source


def _load_adapter(monkeypatch, command: list[str], input_spec: dict | None = None) -> dict:
    monkeypatch.setenv("ALK_SUBPROCESS_COMMAND", json.dumps(command))
    if input_spec is None:
        monkeypatch.delenv("ALK_SUBPROCESS_INPUT", raising=False)
    else:
        monkeypatch.setenv("ALK_SUBPROCESS_INPUT", json.dumps(input_spec))
    namespace: dict = {"__name__": "compiled_command_bridge"}
    exec(_subprocess_adapter_source(), namespace)
    return namespace


@pytest.mark.parametrize(
    ("stdout", "expected_code"),
    [
        (
            '{"jsonrpc":"2.0","id":null,"error":{"code":-32600,"message":"Invalid request","data":"first ACP message must be an initialize request"}}\n',
            -32600,
        ),
        (
            '{"jsonrpc": "2.0", "id": 1, "error": {"code": -32700, "message": "Parse error"}}',
            -32700,
        ),
        (
            '{"jsonrpc": "2.0", "id": "req-42", "error": {"code": -32602, "message": "Invalid params", "data": {"field": "prompt"}}}',
            -32602,
        ),
        (
            '{\n  "jsonrpc": "2.0",\n  "id": null,\n  "error": {\n    "code": -32600,\n    "message": "Invalid request"\n  }\n}\n',
            -32600,
        ),
        (
            '[{"jsonrpc":"2.0","id":null,"error":{"code":-32601,"message":"Method not found"}}]',
            -32601,
        ),
        (
            (
                '{"jsonrpc":"2.0","id":null,"error":{"code":-32600,"message":"Invalid request"}}\n'
                '{"jsonrpc":"2.0","id":null,"error":{"code":-32602,"message":"Invalid params"}}\n'
            ),
            -32600,
        ),
        (
            (
                '[{"jsonrpc":"2.0","id":1,"error":{"code":-32601,"message":"Method not found"}}]\n'
                '{"jsonrpc":"2.0","id":2,"error":{"code":-32600,"message":"Invalid request"}}\n'
            ),
            -32601,
        ),
        (
            "\x1b[31m{\"jsonrpc\":\"2.0\",\"id\":null,\"error\":{\"code\":-32603,\"message\":\"Internal error\"}}\x1b[0m\n",
            -32603,
        ),
        (
            (
                "OpenTelemetry Tracing Details\n"
                "|  FI Project: demo\n"
                "|  Span Processor: BatchSpanProcessor\n\n"
                '{"jsonrpc":"2.0","id":null,"error":{"code":-32600,"message":"Invalid request"}}\n'
            ),
            -32600,
        ),
    ],
    ids=[
        "acp-init-error",
        "parse-error-int-id",
        "string-id-structured-data",
        "pretty-printed-error",
        "batch-error",
        "ndjson-errors",
        "ndjson-batch-and-object",
        "ansi-wrapped",
        "otel-banner-plus-error",
    ],
)
def test_response_text_rejects_strict_jsonrpc_error_envelopes(
    monkeypatch, stdout: str, expected_code: int
) -> None:
    ns = _load_adapter(monkeypatch, [sys.executable, "-c", "pass"])
    with pytest.raises(ns["JsonRpcErrorEnvelopeError"]) as exc_info:
        ns["_response_text"](stdout, "")
    assert isinstance(exc_info.value, RuntimeError)
    assert exc_info.value.code == expected_code


def test_invoke_rejects_acp_stdio_server_returning_jsonrpc_error_with_exit_zero(
    tmp_path: Path, monkeypatch
) -> None:
    acp_script = tmp_path / "fake_acp.py"
    acp_script.write_text(
        "import json, sys\n"
        "_ = sys.stdin.read()\n"
        "print(json.dumps({\n"
        "    'jsonrpc': '2.0',\n"
        "    'id': None,\n"
        "    'error': {\n"
        "        'code': -32600,\n"
        "        'message': 'Invalid request',\n"
        "        'data': 'first ACP message must be an initialize request',\n"
        "    },\n"
        "}))\n",
        encoding="utf-8",
    )
    ns = _load_adapter(monkeypatch, [sys.executable, str(acp_script)])
    payload = {
        "thread_id": "t1",
        "messages": [{"role": "user", "content": "Hello"}],
        "new_message": {"role": "user", "content": "Hello"},
    }
    with pytest.raises(ns["JsonRpcErrorEnvelopeError"]) as exc_info:
        ns["_invoke"](payload)
    assert isinstance(exc_info.value, RuntimeError)
    assert exc_info.value.code == -32600


@pytest.mark.parametrize(
    "stdout",
    [
        "Sure",
        "Could you clarify which order you mean?",
        "Error: missing order ID. Please provide your order number.",
        'I received an Invalid request (-32600) from jsonrpc 2.0 in the logs.',
        '{"answer": "Paris"}',
        '{"error": "order not found"}',
        '{"status": "error", "code": 400, "message": "Invalid request"}',
        '{"jsonrpc": "2.0", "id": 1, "result": {"content": "Hello!"}}',
        '{"jsonrpc": "2.0", "id": 1, "result": "ok", "error": {"code": -1, "message": "both"}}',
        '{"jsonrpc": "2.0", "error": {"code": -32600, "message": "missing id"}}',
        '{"jsonrpc": "2.0", "id": true, "error": {"code": -32600, "message": "bool id"}}',
        '{"jsonrpc": "2.0", "id": 1.5, "error": {"code": -32600, "message": "float id"}}',
        '{"jsonrpc": "2.0", "id": {}, "error": {"code": -32600, "message": "dict id"}}',
        '{"jsonrpc": "2.0", "id": 1, "content": "Here is your answer", "error": {"code": 0, "message": ""}}',
        '{"jsonrpc": "2.0", "id": null, "answer": "Paris", "error": {"code": 0, "message": "none"}}',
        '{"jsonrpc": "2.0", "id": 1, "error": {"code": 0, "message": "", "reply": "All good"}}',
        '{"jsonrpc": "2.0", "id": 1, "error": {"code": true, "message": "bool code"}}',
        '{"jsonrpc": "2.0", "id": 1, "error": {"code": -32600.0, "message": "float code"}}',
        '{"jsonrpc": "2.0", "id": 1, "error": "plain string error"}',
        '{"jsonrpc": "1.0", "id": 1, "error": {"code": -32600, "message": "old version"}}',
        '[{"jsonrpc": "2.0", "id": 1, "result": "ok"}, {"jsonrpc": "2.0", "id": 2, "error": {"code": -32600, "message": "bad"}}]',
        (
            '{"jsonrpc":"2.0","id":1,"error":{"code":-32600,"message":"bad"}}\n'
            '{"jsonrpc":"2.0","id":2,"result":"ok"}'
        ),
        (
            "Here is an example JSON-RPC error payload:\n"
            '{"jsonrpc":"2.0","id":null,"error":{"code":-32600,"message":"Invalid request"}}'
        ),
        "[]",
    ],
    ids=[
        "short-reply",
        "clarifying-reply",
        "plain-error-prose",
        "prose-mentioning-jsonrpc",
        "plain-json-answer",
        "non-jsonrpc-error-json",
        "http-error-json",
        "jsonrpc-success-result",
        "jsonrpc-both-result-and-error",
        "jsonrpc-missing-id",
        "jsonrpc-bool-id",
        "jsonrpc-float-id",
        "jsonrpc-dict-id",
        "jsonrpc-extra-content-key",
        "jsonrpc-extra-answer-key",
        "jsonrpc-extra-error-field",
        "jsonrpc-bool-code",
        "jsonrpc-float-code",
        "jsonrpc-string-error",
        "jsonrpc-v1",
        "jsonrpc-batch-mixed",
        "ndjson-mixed-error-and-result",
        "mixed-prose-and-jsonrpc-example",
        "empty-json-array",
    ],
)
def test_response_text_preserves_normal_short_json_and_mixed_replies(
    monkeypatch, stdout: str
) -> None:
    ns = _load_adapter(monkeypatch, [sys.executable, "-c", "pass"])
    assert ns["_response_text"](stdout, "") == stdout.strip()


def _chat_contract_payload(runtime: dict) -> dict:
    return {
        "agent": "test-chat-agent",
        "modality": "chat",
        "conversational": True,
        "real_use_cases": ["Answer user questions"],
        "data_store": {"kind": "none"},
        "runtime": runtime,
    }


def _problem_codes(result: dict) -> set[str]:
    text = result["content"][0]["text"]
    codes: set[str] = set()
    for line in text.splitlines():
        stripped = line.lstrip(" -*\t")
        if ":" in stripped:
            codes.add(stripped.split(":", 1)[0].strip())
    return codes


def test_contract_refuses_stdio_jsonrpc_and_acp_servers_at_contract_and_validation_time(
    tmp_path: Path,
) -> None:
    from fi.alk.harness.contract import AgentContract, Runtime, RuntimeInterface, generated_chat_interface_problem
    from fi.alk.harness.runtime_repair import (
        UnsupportedChatIngressRefusal,
        detect_unsupported_chat_ingress,
    )
    from fi.alk.harness.tools import accept_contract

    # 1. Explicit ACP CLI flag is refused even without source inspection.
    for flag in ("--acp", "--experimental-acp"):
        rt = Runtime(
            language="node",
            execution="native",
            command=["agent-cli", flag],
            interface=RuntimeInterface(kind="command", protocol="fi.alk"),
        )
        problem = generated_chat_interface_problem(rt)
        assert problem is not None and problem.split(":", 1)[0] == "unsupported-chat-interface"

    # 2. Python hand-written stdio JSON-RPC 2.0 server -> refused at accept_contract & detect_unsupported_chat_ingress.
    py_rpc_src = tmp_path / "py_rpc"
    py_rpc_src.mkdir()
    (py_rpc_src / "server.py").write_text(
        "import json, sys\n"
        "def main():\n"
        "    _ = sys.stdin.read()\n"
        "    print(json.dumps({'jsonrpc': '2.0', 'id': None, 'error': {'code': -32600, 'message': 'Invalid request'}}))\n"
        "if __name__ == '__main__':\n"
        "    main()\n",
        encoding="utf-8",
    )
    py_rpc_payload = _chat_contract_payload(
        {
            "language": "python",
            "execution": "native",
            "command": ["python", "server.py"],
            "interface": {"kind": "command", "protocol": "fi.alk"},
        }
    )
    res_py_rpc = accept_contract(
        py_rpc_payload,
        tmp_path / "out_py_rpc",
        source_root=py_rpc_src,
        require_setup_contract=True,
    )
    assert res_py_rpc.get("is_error") is True
    assert "unsupported-chat-interface" in _problem_codes(res_py_rpc)
    assert not (tmp_path / "out_py_rpc" / "contract.json").exists()
    refusal_py = detect_unsupported_chat_ingress(
        py_rpc_src, AgentContract.model_validate(py_rpc_payload)
    )
    assert isinstance(refusal_py, UnsupportedChatIngressRefusal)
    assert refusal_py.evidence_paths == ("server.py",)

    # 3. Python ACP SDK server -> refused at both layers.
    py_acp_src = tmp_path / "py_acp"
    py_acp_src.mkdir()
    (py_acp_src / "agent_acp.py").write_text(
        "from acp import AgentSideConnection, run_agent\n"
        "if __name__ == '__main__':\n"
        "    run_agent(AgentSideConnection)\n",
        encoding="utf-8",
    )
    py_acp_payload = _chat_contract_payload(
        {
            "language": "python",
            "execution": "native",
            "command": ["python", "agent_acp.py"],
            "interface": {"kind": "command", "protocol": "fi.alk"},
        }
    )
    res_py_acp = accept_contract(
        py_acp_payload,
        tmp_path / "out_py_acp",
        source_root=py_acp_src,
        require_setup_contract=True,
    )
    assert res_py_acp.get("is_error") is True
    assert "unsupported-chat-interface" in _problem_codes(res_py_acp)
    refusal_acp = detect_unsupported_chat_ingress(
        py_acp_src, AgentContract.model_validate(py_acp_payload)
    )
    assert isinstance(refusal_acp, UnsupportedChatIngressRefusal)
    assert refusal_acp.evidence_paths == ("agent_acp.py",)

    # 4. Node/TS @agentclientprotocol/sdk ACP server via npm start -> refused at both layers.
    node_acp_src = tmp_path / "node_acp"
    node_acp_src.mkdir()
    (node_acp_src / "package.json").write_text(
        json.dumps({"name": "acp-agent", "scripts": {"start": "node src/acp.mjs"}}),
        encoding="utf-8",
    )
    (node_acp_src / "src").mkdir()
    (node_acp_src / "src" / "acp.mjs").write_text(
        "import { AgentSideConnection, ndJsonStream } from '@agentclientprotocol/sdk';\n"
        "export const conn = new AgentSideConnection(() => ({}), ndJsonStream(process.stdout, process.stdin));\n",
        encoding="utf-8",
    )
    node_acp_payload = _chat_contract_payload(
        {
            "language": "node",
            "execution": "native",
            "command": ["npm", "start"],
            "interface": {"kind": "command", "protocol": "fi.alk"},
        }
    )
    res_node_acp = accept_contract(
        node_acp_payload,
        tmp_path / "out_node_acp",
        source_root=node_acp_src,
        require_setup_contract=True,
    )
    assert res_node_acp.get("is_error") is True
    assert "unsupported-chat-interface" in _problem_codes(res_node_acp)
    refusal_node = detect_unsupported_chat_ingress(
        node_acp_src, AgentContract.model_validate(node_acp_payload)
    )
    assert isinstance(refusal_node, UnsupportedChatIngressRefusal)
    assert refusal_node.evidence_paths == ("src/acp.mjs",)

    # 4b. Hand-written Node stdio JSON-RPC 2.0 server -> refused at both layers.
    node_rpc_src = tmp_path / "node_rpc"
    node_rpc_src.mkdir()
    (node_rpc_src / "rpc.mjs").write_text(
        "process.stdin.on('data', () => {\n"
        "  console.log(JSON.stringify({ jsonrpc: '2.0', id: null, error: { code: -32600, message: 'Invalid request' } }));\n"
        "});\n",
        encoding="utf-8",
    )
    node_rpc_payload = _chat_contract_payload(
        {
            "language": "node",
            "execution": "native",
            "command": ["node", "rpc.mjs"],
            "interface": {"kind": "command", "protocol": "fi.alk"},
        }
    )
    res_node_rpc = accept_contract(
        node_rpc_payload,
        tmp_path / "out_node_rpc",
        source_root=node_rpc_src,
        require_setup_contract=True,
    )
    assert res_node_rpc.get("is_error") is True
    assert "unsupported-chat-interface" in _problem_codes(res_node_rpc)
    refusal_node_rpc = detect_unsupported_chat_ingress(
        node_rpc_src, AgentContract.model_validate(node_rpc_payload)
    )
    assert isinstance(refusal_node_rpc, UnsupportedChatIngressRefusal)
    assert refusal_node_rpc.evidence_paths == ("rpc.mjs",)

    # 5. Multi-mode repo with ACP entrypoint AND HTTP server: accept_contract refuses
    # kind="command" on ACP so authoring picks HTTP, while detect_unsupported_chat_ingress
    # stays non-terminal (None) and interface.kind="http" is accepted cleanly.
    (py_rpc_src / "http_app.py").write_text(
        "from fastapi import FastAPI\napp = FastAPI()\n",
        encoding="utf-8",
    )
    res_multi_cmd = accept_contract(
        py_rpc_payload,
        tmp_path / "out_multi_cmd",
        source_root=py_rpc_src,
        require_setup_contract=True,
    )
    assert res_multi_cmd.get("is_error") is True
    assert "unsupported-chat-interface" in _problem_codes(res_multi_cmd)
    assert (
        detect_unsupported_chat_ingress(
            py_rpc_src, AgentContract.model_validate(py_rpc_payload)
        )
        is None
    )
    res_multi_http = accept_contract(
        _chat_contract_payload(
            {
                "language": "python",
                "execution": "native",
                "command": ["uvicorn", "http_app:app", "--port", "8000"],
                "interface": {
                    "kind": "http",
                    "protocol": "fi.alk",
                    "port": 8000,
                    "path": "/invoke",
                },
            }
        ),
        tmp_path / "out_multi_http",
        source_root=py_rpc_src,
        require_setup_contract=True,
    )
    assert not res_multi_http.get("is_error"), res_multi_http


def test_contract_preserves_valid_cli_mcp_http_and_local_acp_named_agents(
    tmp_path: Path,
) -> None:
    from fi.alk.harness.contract import AgentContract
    from fi.alk.harness.runtime_repair import detect_unsupported_chat_ingress
    from fi.alk.harness.tools import accept_contract

    # 1. Valid stdin_json CLI + MCP client sending JSON-RPC tools/call.
    mcp_client_src = tmp_path / "mcp_client"
    mcp_client_src.mkdir()
    (mcp_client_src / "cli.py").write_text(
        "import json, sys\n"
        "def main():\n"
        "    payload = json.loads(sys.stdin.read())\n"
        "    req = {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': {'name': 'faq', 'arguments': {}}}\n"
        "    print(payload['new_message']['content'] + str(req['id']))\n"
        "if __name__ == '__main__':\n"
        "    main()\n",
        encoding="utf-8",
    )
    mcp_client_payload = _chat_contract_payload(
        {
            "language": "python",
            "execution": "native",
            "command": ["python", "cli.py"],
            "interface": {"kind": "command", "protocol": "fi.alk"},
        }
    )
    res = accept_contract(
        mcp_client_payload,
        tmp_path / "out_mcp_client",
        source_root=mcp_client_src,
        require_setup_contract=True,
    )
    assert not res.get("is_error"), res
    assert (
        detect_unsupported_chat_ingress(
            mcp_client_src, AgentContract.model_validate(mcp_client_payload)
        )
        is None
    )

    # 2. Valid stdio MCP server declared with interface.kind="mcp".
    mcp_srv_src = tmp_path / "mcp_srv"
    mcp_srv_src.mkdir()
    (mcp_srv_src / "mcp_server.py").write_text(
        "import json, sys\n"
        "def main():\n"
        "    _ = sys.stdin.read()\n"
        "    print(json.dumps({'jsonrpc': '2.0', 'id': 1, 'result': {'tools': []}}))\n"
        "if __name__ == '__main__':\n"
        "    main()\n",
        encoding="utf-8",
    )
    mcp_srv_payload = _chat_contract_payload(
        {
            "language": "python",
            "execution": "native",
            "command": ["python", "mcp_server.py"],
            "interface": {"kind": "mcp", "protocol": "fi.alk"},
        }
    )
    res_mcp = accept_contract(
        mcp_srv_payload,
        tmp_path / "out_mcp_srv",
        source_root=mcp_srv_src,
        require_setup_contract=True,
    )
    assert not res_mcp.get("is_error"), res_mcp
    assert (
        detect_unsupported_chat_ingress(
            mcp_srv_src, AgentContract.model_validate(mcp_srv_payload)
        )
        is None
    )

    # 3. Valid CLI importing a local unrelated package named `acp` and passing `--profile acp`.
    local_acp_src = tmp_path / "local_acp"
    local_acp_src.mkdir()
    (local_acp_src / "cli.py").write_text(
        "import sys\n"
        "from acp import PortalAgent\n"
        "def main():\n"
        "    msg = sys.stdin.read()\n"
        "    print(PortalAgent().reply(msg))\n"
        "if __name__ == '__main__':\n"
        "    main()\n",
        encoding="utf-8",
    )
    local_acp_payload = _chat_contract_payload(
        {
            "language": "python",
            "execution": "native",
            "command": ["python", "cli.py", "--profile", "acp"],
            "interface": {
                "kind": "command",
                "protocol": "fi.alk",
                "command_input": {"mode": "stdin_text"},
            },
        }
    )
    res_local = accept_contract(
        local_acp_payload,
        tmp_path / "out_local_acp",
        source_root=local_acp_src,
        require_setup_contract=True,
    )
    assert not res_local.get("is_error"), res_local
    assert (
        detect_unsupported_chat_ingress(
            local_acp_src, AgentContract.model_validate(local_acp_payload)
        )
        is None
    )

    # 4. Valid Node CLI agent using stdin_text readline (not ACP).
    node_cli_src = tmp_path / "node_cli"
    node_cli_src.mkdir()
    (node_cli_src / "package.json").write_text(
        json.dumps({"name": "node-cli", "scripts": {"start": "node cli.mjs"}}),
        encoding="utf-8",
    )
    (node_cli_src / "cli.mjs").write_text(
        "import readline from 'node:readline/promises';\n"
        "const rl = readline.createInterface({ input: process.stdin, output: process.stdout });\n"
        "console.log(await rl.question(''));\n",
        encoding="utf-8",
    )
    node_cli_payload = _chat_contract_payload(
        {
            "language": "node",
            "execution": "native",
            "command": ["npm", "start"],
            "interface": {
                "kind": "command",
                "protocol": "fi.alk",
                "command_input": {"mode": "stdin_text"},
            },
        }
    )
    res_node = accept_contract(
        node_cli_payload,
        tmp_path / "out_node_cli",
        source_root=node_cli_src,
        require_setup_contract=True,
    )
    assert not res_node.get("is_error"), res_node
    assert (
        detect_unsupported_chat_ingress(
            node_cli_src, AgentContract.model_validate(node_cli_payload)
        )
        is None
    )


def test_validate_once_refuses_stdio_jsonrpc_server_with_unsupported_diagnostic(
    tmp_path: Path, monkeypatch
) -> None:
    import asyncio
    from types import SimpleNamespace

    from fi.alk.harness import authoring_runtime_validation as arv
    from fi.alk.harness import failure_record
    from fi.alk.harness.contract import AgentContract
    from fi.alk.harness.diagnostics import RepairOwner
    from fi.alk.harness.failure_reasons import ReasonCode
    from fi.alk.harness.job import FailureCause

    source = tmp_path / "source"
    source.mkdir()
    (source / "acp_server.py").write_text(
        "import json, sys\n"
        "def main():\n"
        "    _ = sys.stdin.read()\n"
        "    print(json.dumps({'jsonrpc': '2.0', 'id': None, 'error': {'code': -32600, 'message': 'Invalid request'}}))\n"
        "if __name__ == '__main__':\n"
        "    main()\n",
        encoding="utf-8",
    )
    authoring = tmp_path / "authoring"
    authoring.mkdir()
    contract = AgentContract.model_validate(
        _chat_contract_payload(
            {
                "language": "python",
                "execution": "native",
                "command": ["python", "acp_server.py"],
                "interface": {"kind": "command", "protocol": "fi.alk"},
            }
        )
    )
    (authoring / "contract.json").write_text(
        contract.model_dump_json(), encoding="utf-8"
    )
    failure_path = tmp_path / "work-failure.json"
    monkeypatch.setattr(failure_record, "FAILURE_RECORD", failure_path)
    repair_calls: list = []

    async def forbidden_repair(*args, **kwargs):
        repair_calls.append(args)
        raise AssertionError("stdio JSON-RPC server must reject without repair")

    job = SimpleNamespace(metadata={"generic_harness_v1": True}, scenario_count=1)
    with pytest.raises(arv.RuntimeValidationError) as exc_info:
        asyncio.run(
            arv.validate_and_repair(
                job,
                source,
                authoring,
                validate=lambda current_job, current_source, current_authoring: arv.validate_once(
                    current_job,
                    current_source,
                    current_authoring,
                    local_runtime=True,
                    readiness_only=True,
                ),
                repair=forbidden_repair,
                readiness_only=True,
            )
        )

    err = exc_info.value
    assert err.cause is FailureCause.CHAT_INGRESS_UNSUPPORTED
    assert err.reason is not None
    assert err.reason.code is ReasonCode.UNSUPPORTED_CHAT_INGRESS
    assert len(err.diagnostics) == 1
    assert err.diagnostics[0].code == "unsupported_chat_ingress"
    assert err.diagnostics[0].owner is RepairOwner.UNSUPPORTED
    assert err.diagnostics[0].retryable is False
    assert err.diagnostics[0].evidence_refs == ("acp_server.py",)
    assert repair_calls == []
    recorded = json.loads(failure_path.read_text(encoding="utf-8"))
    assert recorded["domain"] == "agent"
