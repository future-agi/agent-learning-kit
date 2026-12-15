"""Offline demo of ProviderBatchBackend (PAR-AL64) using httpx.MockTransport."""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path
from typing import Any

import httpx

from fi.evals.framework import (
    ProviderBatchBackend,
    ProviderBatchConfig,
    UnsupportedBatchProviderError,
)


def build_mock_transport() -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/v1/files":
            return httpx.Response(200, json={"id": "file-demo-in"})
        if request.method == "POST" and request.url.path == "/v1/batches":
            return httpx.Response(
                200,
                json={
                    "id": "batch_demo_1",
                    "status": "completed",
                    "input_file_id": "file-demo-in",
                    "output_file_id": "file-demo-out",
                    "created_at": 100.0,
                    "completed_at": 102.0,
                },
            )
        if request.method == "GET" and request.url.path == "/v1/batches/batch_demo_1":
            return httpx.Response(
                200,
                json={
                    "id": "batch_demo_1",
                    "status": "completed",
                    "output_file_id": "file-demo-out",
                    "created_at": 100.0,
                    "completed_at": 102.0,
                },
            )
        if request.method == "GET" and request.url.path == "/v1/files/file-demo-out/content":
            line = json.dumps(
                {
                    "custom_id": "row-1",
                    "response": {
                        "status_code": 200,
                        "body": {
                            "model": "gpt-4o-mini",
                            "choices": [{"message": {"content": '{"verdict":"pass"}'}}],
                            "usage": {"prompt_tokens": 200, "completion_tokens": 40},
                        },
                    },
                }
            )
            return httpx.Response(200, text=line + "\n")
        return httpx.Response(404)

    return httpx.MockTransport(handler)


def run(output_path: str | Path) -> dict[str, Any]:
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmpdir:
        backend = ProviderBatchBackend(
            ProviderBatchConfig(
                provider="openai",
                model="gpt-4o-mini",
                api_key="demo-offline-key",
                poll_interval_seconds=0.0,
                state_dir=tmpdir,
            ),
            http_client=httpx.Client(transport=build_mock_transport()),
        )
        batch_result = backend.run_batch(
            [{"custom_id": "row-1", "prompt": "Score faithfulness of summary."}]
        )
        unsupported_blocked = False
        try:
            ProviderBatchBackend(ProviderBatchConfig(provider="unsupported_sync_only"))
        except UnsupportedBatchProviderError:
            unsupported_blocked = True

    payload = {
        "job_id": batch_result.job.job_id,
        "provider": batch_result.job.provider,
        "succeeded_count": batch_result.succeeded_count,
        "total_tokens": batch_result.total_tokens,
        "total_cost_usd": batch_result.total_cost_usd,
        "unsupported_blocked": unsupported_blocked,
    }
    out.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return payload


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else "artifacts/provider-batch-demo.json"
    print(json.dumps(run(target), indent=2, sort_keys=True))
