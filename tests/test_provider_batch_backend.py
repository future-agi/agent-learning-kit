"""Offline mocked unit tests for ProviderBatchBackend (PAR-AL64 / OME-2672)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from fi.evals.framework import (
    ProviderBatchBackend,
    ProviderBatchConfig,
    ProviderBatchError,
    ProviderBatchRowRequest,
    TaskStatus,
    UnsupportedBatchProviderError,
)
from fi.evals.framework.backends import SUPPORTED_BATCH_PROVIDERS


def test_unsupported_provider_refuses_without_sync_fallback() -> None:
    calls: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(200, json={})

    client = httpx.Client(transport=httpx.MockTransport(_handler))
    for bad_provider in ("bedrock", "cohere", "ollama", "vertex", "unknown"):
        with pytest.raises(UnsupportedBatchProviderError, match="does not support Batch API mode"):
            ProviderBatchBackend(
                ProviderBatchConfig(provider=bad_provider, api_key="k"),
                http_client=client,
            )
    assert calls == [], "unsupported provider must fail closed before making any HTTP call"

    with pytest.raises(ProviderBatchError, match="requires an explicit base_url"):
        ProviderBatchBackend(
            ProviderBatchConfig(provider="openai_compatible", api_key="k"),
            http_client=client,
        )


def test_missing_api_key_refuses_without_http_or_sync_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    calls: list[str] = []
    client = httpx.Client(
        transport=httpx.MockTransport(lambda req: calls.append(str(req.url)) or httpx.Response(200))
    )
    backend = ProviderBatchBackend(
        ProviderBatchConfig(provider="openai", model="gpt-4o-mini"),
        http_client=client,
    )
    with pytest.raises(ProviderBatchError, match="missing API key"):
        backend.submit_batch_requests([{"custom_id": "r1", "prompt": "hi"}])
    assert calls == []


def test_openai_batch_full_lifecycle_jsonl_cost_and_errors(tmp_path: Path) -> None:
    uploaded_jsonl: list[str] = []
    poll_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal poll_count
        path = request.url.path
        if request.method == "POST" and path == "/v1/files":
            assert request.headers["authorization"] == "Bearer sk-test"
            uploaded_jsonl.append(request.content.decode("utf-8", errors="replace"))
            return httpx.Response(200, json={"id": "file-in-123"})
        if request.method == "POST" and path == "/v1/batches":
            body = json.loads(request.content.decode("utf-8"))
            assert body["input_file_id"] == "file-in-123"
            assert body["endpoint"] == "/v1/chat/completions"
            assert body["completion_window"] == "24h"
            return httpx.Response(
                200,
                json={
                    "id": "batch_oa_1",
                    "status": "validating",
                    "input_file_id": "file-in-123",
                    "created_at": 1000.0,
                    "request_counts": {"total": 2, "completed": 0, "failed": 0},
                },
            )
        if request.method == "GET" and path == "/v1/batches/batch_oa_1":
            poll_count += 1
            if poll_count == 1:
                return httpx.Response(
                    200,
                    json={
                        "id": "batch_oa_1",
                        "status": "in_progress",
                        "created_at": 1000.0,
                        "request_counts": {"total": 2, "completed": 1, "failed": 0},
                    },
                )
            return httpx.Response(
                200,
                json={
                    "id": "batch_oa_1",
                    "status": "completed",
                    "input_file_id": "file-in-123",
                    "output_file_id": "file-out-456",
                    "error_file_id": "file-err-789",
                    "created_at": 1000.0,
                    "completed_at": 1012.5,
                    "request_counts": {"total": 2, "completed": 1, "failed": 1},
                },
            )
        if request.method == "GET" and path == "/v1/files/file-out-456/content":
            line = json.dumps(
                {
                    "custom_id": "case-1",
                    "response": {
                        "status_code": 200,
                        "body": {
                            "model": "gpt-4o-mini",
                            "choices": [{"message": {"content": '{"score": 1.0, "passed": true}'}}],
                            "usage": {
                                "prompt_tokens": 1000,
                                "completion_tokens": 500,
                                "total_tokens": 1500,
                                "prompt_tokens_details": {"cached_tokens": 200},
                            },
                        },
                    },
                }
            )
            return httpx.Response(200, text=line + "\n")
        if request.method == "GET" and path == "/v1/files/file-err-789/content":
            err_line = json.dumps(
                {
                    "custom_id": "case-2",
                    "error": {"code": "rate_limit", "message": "batch quota exceeded"},
                }
            )
            return httpx.Response(200, text=err_line + "\n")
        return httpx.Response(404, json={"error": f"unexpected route {request.method} {path}"})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    state_dir = tmp_path / "batch_state"
    backend = ProviderBatchBackend(
        ProviderBatchConfig(
            provider="openai",
            model="gpt-4o-mini",
            api_key="sk-test",
            poll_interval_seconds=0.0,
            state_dir=str(state_dir),
        ),
        http_client=client,
    )

    result = backend.run_batch(
        [
            ProviderBatchRowRequest(
                custom_id="case-1",
                messages=[{"role": "user", "content": "Evaluate answer A"}],
            ),
            {"custom_id": "case-2", "prompt": "Evaluate answer B"},
        ],
        metadata={"suite": "eval-1"},
    )

    assert result.job.job_id == "batch_oa_1"
    assert (state_dir / "batch_oa_1.json").is_file()
    assert uploaded_jsonl and '"custom_id": "case-1"' in uploaded_jsonl[0]
    assert result.succeeded_count == 1
    assert result.failed_count == 1
    assert [r.custom_id for r in result.rows] == ["case-1", "case-2"]

    r1 = result.by_custom_id["case-1"]
    assert r1.succeeded is True
    assert r1.parsed_json == {"score": 1.0, "passed": True}
    assert r1.input_tokens == 1000
    assert r1.output_tokens == 500
    assert r1.cached_tokens == 200
    assert r1.batch_discount_applied is True
    # gpt-4o-mini batch rate: $0.075/1M in + $0.30/1M out
    assert r1.cost_usd == pytest.approx(0.000075 + 0.00015, rel=1e-6)
    assert r1.latency_ms == pytest.approx(12500.0)
    assert result.elapsed_seconds == pytest.approx(12.5)
    assert result.cost_known is True

    r2 = result.by_custom_id["case-2"]
    assert r2.succeeded is False
    assert r2.status == "errored"
    assert "batch quota exceeded" in json.dumps(r2.error)


def test_anthropic_batch_lifecycle_and_resumable_tracking(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "POST" and path == "/v1/messages/batches":
            assert request.headers["x-api-key"] == "ant-key"
            assert request.headers["anthropic-version"] == "2023-06-01"
            body = json.loads(request.content.decode("utf-8"))
            assert len(body["requests"]) == 2
            assert body["requests"][0]["params"]["system"] == "Be strict."
            return httpx.Response(
                200,
                json={
                    "id": "msgbatch_01",
                    "processing_status": "in_progress",
                    "request_counts": {"processing": 2, "succeeded": 0, "errored": 0},
                },
            )
        if request.method == "GET" and path == "/v1/messages/batches/msgbatch_01":
            return httpx.Response(
                200,
                json={
                    "id": "msgbatch_01",
                    "processing_status": "ended",
                    "results_url": "https://api.anthropic.com/v1/messages/batches/msgbatch_01/results",
                    "request_counts": {"processing": 0, "succeeded": 2, "errored": 0},
                },
            )
        if request.method == "GET" and path == "/v1/messages/batches/msgbatch_01/results":
            lines = [
                json.dumps(
                    {
                        "custom_id": "ant-2",
                        "result": {
                            "type": "succeeded",
                            "message": {
                                "model": "claude-3-5-haiku-20241022",
                                "content": [{"type": "text", "text": "FAIL"}],
                                "usage": {"input_tokens": 500, "output_tokens": 100},
                            },
                        },
                    }
                ),
                json.dumps(
                    {
                        "custom_id": "ant-1",
                        "result": {
                            "type": "succeeded",
                            "message": {
                                "model": "claude-3-5-haiku-20241022",
                                "content": [{"type": "text", "text": "PASS"}],
                                "usage": {
                                    "input_tokens": 400,
                                    "output_tokens": 50,
                                    "cache_read_input_tokens": 100,
                                },
                            },
                        },
                    }
                ),
            ]
            return httpx.Response(200, text="\n".join(lines) + "\n")
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    client1 = httpx.Client(transport=transport)
    state_dir = tmp_path / "ant_state"
    backend1 = ProviderBatchBackend(
        ProviderBatchConfig(
            provider="anthropic",
            model="claude-3-5-haiku-20241022",
            api_key="ant-key",
            state_dir=str(state_dir),
            poll_interval_seconds=0.0,
        ),
        http_client=client1,
    )
    job = backend1.submit_batch_requests(
        [
            {
                "custom_id": "ant-1",
                "messages": [
                    {"role": "system", "content": "Be strict."},
                    {"role": "user", "content": "Grade 1"},
                ],
            },
            {"custom_id": "ant-2", "prompt": "Grade 2"},
        ]
    )
    assert job.job_id == "msgbatch_01"
    saved_path = state_dir / "msgbatch_01.json"
    assert saved_path.is_file()

    # Resume from a fresh backend instance using persisted state file
    client2 = httpx.Client(transport=transport)
    backend2 = ProviderBatchBackend(
        ProviderBatchConfig(
            provider="anthropic",
            model="claude-3-5-haiku-20241022",
            api_key="ant-key",
            state_dir=str(state_dir),
            poll_interval_seconds=0.0,
        ),
        http_client=client2,
    )
    resumed = backend2.resume_batch("msgbatch_01")
    assert resumed.status == "completed"
    res = backend2.fetch_batch_results(resumed)
    # Row ordering preserved despite provider returning ant-2 before ant-1
    assert [r.custom_id for r in res.rows] == ["ant-1", "ant-2"]
    assert res.rows[0].content == "PASS"
    assert res.rows[0].cached_tokens == 100
    assert res.rows[1].content == "FAIL"
    assert res.total_input_tokens == 900
    assert res.total_output_tokens == 150
    assert res.total_cost_usd is not None and res.total_cost_usd > 0

    # Cross-provider resume refusal
    other = ProviderBatchBackend(
        ProviderBatchConfig(provider="openai", api_key="x"),
        http_client=client2,
    )
    with pytest.raises(UnsupportedBatchProviderError):
        other.load_job(saved_path)


def test_unknown_model_pricing_preserves_none_cost_never_zero() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/custom/v1/files":
            return httpx.Response(200, json={"id": "f1"})
        if request.method == "POST" and request.url.path == "/custom/v1/batches":
            return httpx.Response(
                200,
                json={
                    "id": "b1",
                    "status": "completed",
                    "output_file_id": "f2",
                    "created_at": 10.0,
                    "completed_at": 11.0,
                },
            )
        if request.method == "GET" and request.url.path == "/custom/v1/batches/b1":
            return httpx.Response(
                200,
                json={
                    "id": "b1",
                    "status": "completed",
                    "output_file_id": "f2",
                    "created_at": 10.0,
                    "completed_at": 11.0,
                },
            )
        if request.method == "GET" and request.url.path == "/custom/v1/files/f2/content":
            return httpx.Response(
                200,
                text=json.dumps(
                    {
                        "custom_id": "row-0",
                        "response": {
                            "status_code": 200,
                            "body": {
                                "model": "custom-unlisted-model-v9",
                                "choices": [{"message": {"content": "ok"}}],
                                "usage": {"prompt_tokens": 50, "completion_tokens": 10},
                            },
                        },
                    }
                )
                + "\n",
            )
        return httpx.Response(404)

    backend = ProviderBatchBackend(
        ProviderBatchConfig(
            provider="openai_compatible",
            base_url="https://batch.example.test/custom/v1",
            model="custom-unlisted-model-v9",
            api_key="tok",
            poll_interval_seconds=0.0,
        ),
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    res = backend.run_batch([{"custom_id": "row-0", "prompt": "hello"}])
    assert res.rows[0].cost_usd is None
    assert res.total_cost_usd is None
    assert res.cost_known is False


def test_backend_interface_submit_status_cancel_and_timeout() -> None:
    cancelled = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal cancelled
        if request.url.path == "/v1/files":
            return httpx.Response(200, json={"id": "f-in"})
        if request.method == "POST" and request.url.path == "/v1/batches":
            return httpx.Response(200, json={"id": "b-abc", "status": "in_progress"})
        if request.method == "POST" and request.url.path == "/v1/batches/b-abc/cancel":
            cancelled = True
            return httpx.Response(200, json={"id": "b-abc", "status": "cancelling"})
        if request.method == "GET" and request.url.path == "/v1/batches/b-abc":
            return httpx.Response(
                200,
                json={"id": "b-abc", "status": "cancelled" if cancelled else "in_progress"},
            )
        return httpx.Response(404)

    class _JudgeTask:
        def build_batch_request(self, prompt: str) -> dict[str, Any]:
            return {"custom_id": f"cid:{prompt}", "prompt": prompt}

        def parse_batch_response(self, row: Any) -> str:
            return str(row.content)

    backend = ProviderBatchBackend(
        ProviderBatchConfig(
            provider="openai",
            model="gpt-4o-mini",
            api_key="k",
            poll_interval_seconds=0.0,
        ),
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    # Arbitrary non-batchable callable must NOT execute synchronously
    with pytest.raises(UnsupportedBatchProviderError):
        backend.submit(lambda x: x + 1, args=(1,))

    handles = backend.submit_batch(
        [
            (_JudgeTask(), ("q1",), {}, None),
            (_JudgeTask(), ("q2",), {}, None),
        ]
    )
    assert len(handles) == 2
    assert handles[0].metadata["provider_job_id"] == "b-abc"
    assert backend.get_status(handles[0]) == TaskStatus.RUNNING

    with pytest.raises(TimeoutError):
        backend.wait_for_batch("b-abc", poll_interval=0.0, timeout=0.0)

    assert backend.cancel(handles[0]) is True
    assert backend.get_status(handles[0]) == TaskStatus.CANCELLED
    assert set(SUPPORTED_BATCH_PROVIDERS) == {"openai", "anthropic", "openai_compatible"}
