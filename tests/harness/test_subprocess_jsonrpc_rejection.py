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
