"""Unit tests for B2: PolicyCaptureProxy, model rewrite, build_grpo_batch, and TRL rollout_func."""

from __future__ import annotations

import http.client
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from fi.alk import trainer as sdk
from fi.alk.trainer_adapters.policy_capture import (
    ATTEMPT_HEADER,
    CALL_SEQ_HEADER,
    EPISODE_HEADER,
    PolicyCaptureProxy,
    build_grpo_batch,
    make_path_b_rollout_func,
)


def _start_fake_vllm() -> tuple[ThreadingHTTPServer, list[dict[str, Any]], str]:
    seen: list[dict[str, Any]] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args: object) -> None:
            return

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("content-length") or 0)
            raw = self.rfile.read(length) if length else b"{}"
            body = json.loads(raw.decode("utf-8"))
            seen.append(
                {
                    "path": self.path,
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                    "body": body,
                }
            )
            if body.get("stream"):
                chunks = [
                    {
                        "id": "cmpl-1",
                        "model": body.get("model"),
                        "prompt_token_ids": [10, 11],
                        "choices": [
                            {
                                "index": 0,
                                "delta": {"content": "hi"},
                                "token_ids": [21],
                                "logprobs": {
                                    "content": [
                                        {"token": "token_id:21", "logprob": -0.2}
                                    ]
                                },
                            }
                        ],
                    },
                    {
                        "id": "cmpl-1",
                        "model": body.get("model"),
                        "choices": [
                            {
                                "index": 0,
                                "delta": {"content": "!"},
                                "token_ids": [22],
                                "logprobs": {
                                    "content": [
                                        {"token": "token_id:22", "logprob": -0.3}
                                    ]
                                },
                            }
                        ],
                    },
                ]
                payload = (
                    b"".join(
                        f"data: {json.dumps(c)}\n\n".encode("utf-8") for c in chunks
                    )
                    + b"data: [DONE]\n\n"
                )
                self.send_response(200)
                self.send_header("content-type", "text/event-stream")
                self.send_header("content-length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return

            answer = {
                "id": "cmpl-1",
                "model": body.get("model"),
                "prompt_token_ids": [1, 2, 3],
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "ok"},
                        "token_ids": [4, 5],
                        "logprobs": {
                            "content": [
                                {"token": "token_id:4", "logprob": -0.1},
                                {"token": "token_id:5", "logprob": -0.4},
                            ]
                        },
                    }
                ],
            }
            encoded = json.dumps(answer).encode("utf-8")
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, seen, f"http://127.0.0.1:{server.server_address[1]}/v1"


def _post(
    url: str, path: str, body: dict[str, Any], headers: dict[str, str] | None = None
) -> tuple[int, bytes]:
    from urllib.parse import urlsplit

    parsed = urlsplit(url)
    conn = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=5)
    req_headers = {"Content-Type": "application/json", **(headers or {})}
    conn.request(
        "POST", path, body=json.dumps(body).encode("utf-8"), headers=req_headers
    )
    resp = conn.getresponse()
    data = resp.read()
    conn.close()
    return resp.status, data


def _request_status(
    url: str, method: str, path: str, headers: dict[str, str] | None = None
) -> int:
    from urllib.parse import urlsplit

    parsed = urlsplit(url)
    conn = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=5)
    conn.request(method, path, headers=headers or {})
    resp = conn.getresponse()
    resp.read()
    conn.close()
    return resp.status


def test_policy_capture_proxy_rewrites_model_injects_logprobs_and_records_tokens(
    tmp_path: Path,
) -> None:
    vllm, seen, vllm_url = _start_fake_vllm()
    log_file = tmp_path / "capture.jsonl"
    try:
        with PolicyCaptureProxy(
            vllm_url,
            served_model="Qwen/Qwen2.5-3B-Instruct",
            log_path=log_file,
        ) as proxy:
            status, _ = _post(
                proxy.url,
                "/v1/chat/completions",
                {"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
                headers={
                    "Authorization": f"Bearer {proxy.inbound_api_key}",
                    EPISODE_HEADER: "ep-1",
                    ATTEMPT_HEADER: "2",
                    CALL_SEQ_HEADER: "1",
                },
            )
            assert status == 200

            # Also verify /policy/{episode_id}/{attempt}/v1/... path parsing
            status_path, _ = _post(
                proxy.url,
                "/policy/ep-2/3/v1/chat/completions",
                {
                    "model": "claude-3-5-sonnet",
                    "messages": [{"role": "user", "content": "path"}],
                },
                headers={"Authorization": f"Bearer {proxy.inbound_api_key}"},
            )
            assert status_path == 200

            rows = proxy.records()
            assert len(rows) == 2

            assert seen[0]["path"] == "/v1/chat/completions"
            assert seen[0]["body"]["model"] == "Qwen/Qwen2.5-3B-Instruct"
            assert seen[0]["body"]["logprobs"] is True
            assert seen[0]["body"]["return_tokens_as_token_ids"] is True
            assert seen[0]["body"]["return_token_ids"] is True
            assert seen[0]["headers"][EPISODE_HEADER.lower()] == "ep-1"
            assert seen[0]["headers"][ATTEMPT_HEADER.lower()] == "2"
            assert seen[0]["headers"][CALL_SEQ_HEADER.lower()] == "1"

            assert seen[1]["path"] == "/v1/chat/completions"
            assert seen[1]["body"]["model"] == "Qwen/Qwen2.5-3B-Instruct"

            assert rows[0] == {
                "episode_id": "ep-1",
                "attempt_id": "2",
                "attempt": 2,
                "call_seq": 1,
                "prompt_token_ids": [1, 2, 3],
                "completion_token_ids": [4, 5],
                "logprobs": [-0.1, -0.4],
                "model": "Qwen/Qwen2.5-3B-Instruct",
                "original_model": "gpt-4o",
                "complete": True,
                "has_tools": False,
                "constrained": False,
                "finish_reason": None,
            }
            assert rows[1] == {
                "episode_id": "ep-2",
                "attempt_id": "3",
                "attempt": 3,
                "call_seq": 1,
                "prompt_token_ids": [1, 2, 3],
                "completion_token_ids": [4, 5],
                "logprobs": [-0.1, -0.4],
                "model": "Qwen/Qwen2.5-3B-Instruct",
                "original_model": "claude-3-5-sonnet",
                "complete": True,
                "has_tools": False,
                "constrained": False,
                "finish_reason": None,
            }

        jsonl_lines = [json.loads(line) for line in log_file.read_text().splitlines()]
        assert len(jsonl_lines) == 2
        assert jsonl_lines[0]["episode_id"] == "ep-1"
    finally:
        vllm.shutdown()
        vllm.server_close()


def test_build_grpo_batch_joins_winning_attempt_drops_none_and_groups_by_task() -> None:
    run_episodes = {
        "run_id": "run-1",
        "state": "completed",
        "episodes": [
            {
                "episode_id": "ep-1",
                "attempt_number": 2,
                "task_spec": "task-a",
                "reward": 1.0,
            },
            {
                "episode_id": "ep-2",
                "attempt_number": 1,
                "task_spec": "task-a",
                "reward": 0.0,
            },
            {
                "episode_id": "ep-3",
                "attempt_number": 1,
                "task_spec": "task-a",
                "reward": None,
            },
            {
                "episode_id": "ep-4",
                "attempt_number": 1,
                "task_spec": "task-b",
                "reward": 0.5,
            },
        ],
    }
    capture_rows = [
        # Failed attempt 1 for ep-1: must be ignored
        {
            "episode_id": "ep-1",
            "attempt": 1,
            "call_seq": 1,
            "prompt_token_ids": [99],
            "completion_token_ids": [98],
            "logprobs": [-9.9],
            "model": "qwen",
        },
        # Winning attempt 2 for ep-1 (out of order call_seq to test sorting)
        {
            "episode_id": "ep-1",
            "attempt": 2,
            "call_seq": 2,
            "prompt_token_ids": [1, 2, 3],
            "completion_token_ids": [6, 7],
            "logprobs": [-0.2, -0.3],
            "model": "qwen",
        },
        {
            "episode_id": "ep-1",
            "attempt": 2,
            "call_seq": 1,
            "prompt_token_ids": [1, 2],
            "completion_token_ids": [4, 5],
            "logprobs": [-0.1, -0.1],
            "model": "qwen",
        },
        # ep-2
        {
            "episode_id": "ep-2",
            "attempt": 1,
            "call_seq": 1,
            "prompt_token_ids": [10],
            "completion_token_ids": [11],
            "logprobs": [-0.5],
            "model": "qwen",
        },
        # ep-3 (reward is None -> must be dropped)
        {
            "episode_id": "ep-3",
            "attempt": 1,
            "call_seq": 1,
            "prompt_token_ids": [20],
            "completion_token_ids": [21],
            "logprobs": [-0.6],
            "model": "qwen",
        },
        # ep-4 (task-b)
        {
            "episode_id": "ep-4",
            "attempt": 1,
            "call_seq": 1,
            "prompt_token_ids": [30],
            "completion_token_ids": [31],
            "logprobs": [-0.7],
            "model": "qwen",
        },
    ]

    batch = build_grpo_batch(run_episodes, capture_rows)
    assert set(batch.keys()) == {"task-a", "task-b"}
    assert [s["episode_id"] for s in batch["task-a"]] == ["ep-1", "ep-2"]
    ep1 = batch["task-a"][0]
    assert ep1["attempt"] == 2
    assert ep1["reward"] == 1.0
    assert [c["call_seq"] for c in ep1["calls"]] == [1, 2]
    assert len(ep1["turns"]) == 2
    assert ep1["turns"][0]["prompt_token_ids"] == [1, 2]
    assert ep1["turns"][0]["completion_token_ids"] == [4, 5]
    assert ep1["turns"][0]["logprobs"] == [-0.1, -0.1]
    assert ep1["turns"][1]["prompt_token_ids"] == [1, 2, 3]
    assert ep1["turns"][1]["completion_token_ids"] == [6, 7]
    assert ep1["turns"][1]["logprobs"] == [-0.2, -0.3]
    assert ep1["prompt_token_ids"] == [1, 2]
    assert ep1["completion_token_ids"] == [4, 5]
    assert ep1["logprobs"] == [-0.1, -0.1]

    assert [s["episode_id"] for s in batch["task-b"]] == ["ep-4"]


def test_make_path_b_rollout_func_returns_aligned_columns(monkeypatch) -> None:
    vllm, _seen, vllm_url = _start_fake_vllm()
    try:
        with PolicyCaptureProxy(vllm_url, served_model="Qwen/Qwen2.5-3B") as proxy:

            def fake_start_run(env, **kwargs):
                status, _ = _post(
                    proxy.url,
                    "/v1/chat/completions",
                    {
                        "model": "gpt-4o",
                        "messages": [{"role": "user", "content": "t1"}],
                    },
                    headers={
                        "Authorization": f"Bearer {proxy.inbound_api_key}",
                        EPISODE_HEADER: "ep-r1",
                        ATTEMPT_HEADER: "1",
                        CALL_SEQ_HEADER: "1",
                    },
                )
                assert status == 200
                return {"run_id": "run-xyz", "state": "running"}

            def fake_run_episodes(run_id, **kwargs):
                return {
                    "run_id": run_id,
                    "state": "completed",
                    "episodes": [
                        {
                            "episode_id": "ep-r1",
                            "attempt_number": 1,
                            "task_spec": "t1",
                            "reward": 1.0,
                        },
                        {
                            "episode_id": "ep-r2",
                            "attempt_number": 1,
                            "task_spec": "t1",
                            "reward": None,
                        },
                    ],
                }

            monkeypatch.setattr(sdk, "start_run", fake_start_run)
            monkeypatch.setattr(sdk, "run_episodes", fake_run_episodes)

            rollout_func = make_path_b_rollout_func(
                "retail@base",
                proxy=proxy,
                policy_base_url="https://tunnel.example/v1",
                trials=2,
                poll_interval=0.0,
                sleep_fn=lambda _s: None,
            )
            out = rollout_func(["t1"], None)
            assert out == {
                "prompt_ids": [[1, 2, 3], [0]],
                "completion_ids": [[4, 5], [0]],
                "logprobs": [[-0.1, -0.4], [0.0]],
                "env_mask": [[1, 1], [0]],
                "rewards": [1.0, None],
            }
    finally:
        vllm.shutdown()
        vllm.server_close()


def test_policy_capture_proxy_enforces_inbound_bearer_auth() -> None:
    vllm, _seen, vllm_url = _start_fake_vllm()
    try:
        with pytest.raises(ValueError, match="inbound_api_key"):
            PolicyCaptureProxy(vllm_url, inbound_api_key="")
        with pytest.raises(ValueError, match="inbound_api_key"):
            PolicyCaptureProxy(vllm_url, inbound_api_key="   ")
        with pytest.raises(ValueError, match="inbound_api_key"):
            PolicyCaptureProxy(vllm_url, inbound_api_key=" padded ")
        with pytest.raises(ValueError, match="inbound_api_key"):
            PolicyCaptureProxy(vllm_url, inbound_api_key="cl\u00e9")

        with PolicyCaptureProxy(vllm_url) as proxy:
            assert proxy.inbound_api_key
            assert proxy.inbound_api_key != "fi-path-b"

            bearer = {"Authorization": f"Bearer {proxy.inbound_api_key}"}
            wrong = {"Authorization": "Bearer wrong-token"}
            non_ascii = {"Authorization": "Bearer cl\u00e9"}
            for method in ("GET", "HEAD", "PUT", "PATCH", "DELETE", "OPTIONS"):
                assert _request_status(proxy.url, method, "/v1/models") == 401
                assert _request_status(proxy.url, method, "/v1/models", wrong) == 401
                assert _request_status(proxy.url, method, "/v1/models", bearer) == 405
            assert _request_status(proxy.url, "GET", "/v1/models", non_ascii) == 401

            unauth_status, _ = _post(
                proxy.url,
                "/v1/chat/completions",
                {"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
                headers={EPISODE_HEADER: "ep-auth"},
            )
            assert unauth_status == 401

            bad_status, _ = _post(
                proxy.url,
                "/v1/chat/completions",
                {"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
                headers={
                    "Authorization": "Bearer fi-path-b",
                    EPISODE_HEADER: "ep-auth",
                },
            )
            assert bad_status == 401

            ok_status, _ = _post(
                proxy.url,
                "/v1/chat/completions",
                {"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
                headers={
                    "Authorization": f"Bearer {proxy.inbound_api_key}",
                    EPISODE_HEADER: "ep-auth",
                },
            )
            assert ok_status == 200

            with pytest.raises(ValueError, match="policy_api_key"):
                make_path_b_rollout_func(
                    "retail@base",
                    proxy=None,
                    policy_base_url="https://tunnel.example/v1",
                )
    finally:
        vllm.shutdown()
        vllm.server_close()


def test_policy_capture_proxy_streams_sse_responses_without_502() -> None:
    vllm, _seen, vllm_url = _start_fake_vllm()
    try:
        with PolicyCaptureProxy(vllm_url) as proxy:
            status, body = _post(
                proxy.url,
                "/v1/chat/completions",
                {
                    "model": "gpt-4o",
                    "stream": True,
                    "messages": [{"role": "user", "content": "hi"}],
                },
                headers={
                    "Authorization": f"Bearer {proxy.inbound_api_key}",
                    EPISODE_HEADER: "ep-stream",
                },
            )
            assert status == 200
            assert b"data: [DONE]" in body
    finally:
        vllm.shutdown()
        vllm.server_close()
