"""Unit tests for PolicyCaptureProxy and TRL Path B rollout_func."""

from __future__ import annotations

import http.client
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Iterator, Mapping

import pytest

from fi.alk.harness.policy_relay import PolicyRelay
from fi.alk.trainer_adapters import PolicyCaptureProxy
from fi.alk.trainer_adapters.policy_capture import ATTEMPT_HEADER, EPISODE_HEADER
from fi.alk.trainer_adapters.trl import join_path_b_rollouts, path_b_rollout_func


class _MockVLLMServer:
    """In-process mock vLLM OpenAI-compatible server that records requests and returns token IDs + logprobs."""

    def __init__(self, *, mode: str = "chat") -> None:
        self.mode = mode
        self.seen: list[dict[str, Any]] = []
        self.mismatch_lengths = False
        parent = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_args: object) -> None:
                return

            def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
                length = int(self.headers.get("content-length") or 0)
                raw = self.rfile.read(length) if length else b"{}"
                payload = json.loads(raw.decode("utf-8"))
                parent.seen.append(
                    {
                        "path": self.path,
                        "headers": {k.lower(): v for k, v in self.headers.items()},
                        "body": payload,
                    }
                )
                if parent.mode == "chat":
                    lps = (
                        [{"token": "hi", "logprob": -0.1}]
                        if parent.mismatch_lengths
                        else [
                            {"token": "hi", "logprob": -0.1},
                            {"token": "!", "logprob": -0.2},
                        ]
                    )
                    resp = {
                        "id": "chatcmpl-vllm-1",
                        "model": payload.get("model", "qwen-test"),
                        "prompt_token_ids": [1, 2, 3],
                        "choices": [
                            {
                                "index": 0,
                                "message": {"role": "assistant", "content": "hi!"},
                                "finish_reason": "stop",
                                "token_ids": [101, 102],
                                "logprobs": {"content": lps},
                            }
                        ],
                    }
                else:
                    resp = {
                        "id": "cmpl-vllm-1",
                        "model": payload.get("model", "qwen-test"),
                        "prompt_ids": [4, 5],
                        "choices": [
                            {
                                "index": 0,
                                "text": "ok",
                                "finish_reason": "length",
                                "completion_ids": [201, 202],
                                "logprobs": {"token_logprobs": [-0.3, -0.4]},
                            }
                        ],
                    }
                data = json.dumps(resp).encode("utf-8")
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}/v1"

    @property
    def root_url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def mock_vllm():
    srv = _MockVLLMServer(mode="chat")
    yield srv
    srv.close()


def _post_json(
    base_url: str,
    path: str,
    body: dict[str, Any],
    *,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, Any]]:
    port = int(base_url.split(":")[2].split("/")[0])
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    req_headers = {"Content-Type": "application/json"}
    if headers:
        req_headers.update(headers)
    conn.request("POST", path, body=json.dumps(body), headers=req_headers)
    resp = conn.getresponse()
    data = json.loads(resp.read().decode("utf-8"))
    conn.close()
    return resp.status, data


def test_proxy_header_and_path_modes_key_identically_and_inject_flags(
    mock_vllm: _MockVLLMServer,
) -> None:
    with PolicyCaptureProxy(mock_vllm.url, api_key="upstream-secret") as proxy:
        assert proxy.url.endswith("/v1")
        assert not proxy.base_url.endswith("/v1")
        assert proxy.path_url == proxy.base_url

        # Header mode (default attempt=1)
        status, resp = _post_json(
            proxy.base_url,
            "/v1/chat/completions",
            {"model": "qwen-7b", "messages": [{"role": "user", "content": "hi"}]},
            headers={
                "Authorization": f"Bearer {proxy.inbound_api_key}",
                EPISODE_HEADER: "ep-1/sub",
            },
        )
        assert status == 200
        assert resp["choices"][0]["message"]["content"] == "hi!"

        # Path mode (attempt=2, URL-encoded episode_id)
        status2, _ = _post_json(
            proxy.base_url,
            "/fi/ep-1%2Fsub/2/v1/chat/completions",
            {"model": "qwen-7b", "messages": [{"role": "user", "content": "again"}]},
            headers={"Authorization": f"Bearer {proxy.inbound_api_key}"},
        )
        assert status2 == 200

        # Header mode (explicit attempt=2, same episode)
        status3, _ = _post_json(
            proxy.base_url,
            "/v1/chat/completions",
            {"model": "qwen-7b", "messages": [{"role": "user", "content": "third"}]},
            headers={
                "Authorization": f"Bearer {proxy.inbound_api_key}",
                EPISODE_HEADER: "ep-1/sub",
                ATTEMPT_HEADER: "2",
            },
        )
        assert status3 == 200

        assert len(mock_vllm.seen) == 3
        for req in mock_vllm.seen:
            assert req["path"] == "/v1/chat/completions"
            assert req["body"]["logprobs"] is True
            assert req["body"]["return_token_ids"] is True
            assert req["headers"]["authorization"] == "Bearer upstream-secret"

        att1 = proxy.calls("ep-1/sub", attempt=1)
        att2 = proxy.calls("ep-1/sub", attempt=2)
        assert len(att1) == 1
        assert len(att2) == 2
        assert att1[0] == {
            "call_index": 0,
            "call_seq": 1,
            "attempt_id": "1",
            "attempt_number": 1,
            "model": "qwen-7b",
            "prompt_token_ids": [1, 2, 3],
            "completion_token_ids": [101, 102],
            "logprobs": [-0.1, -0.2],
            "finish_reason": "stop",
            "complete": True,
            "has_tools": False,
            "constrained": False,
        }
        assert [c["call_index"] for c in att2] == [0, 1]
        assert [c["attempt_number"] for c in att2] == [2, 2]
        assert set(proxy.all_calls().keys()) == {("ep-1/sub", "1"), ("ep-1/sub", "2")}

        proxy.clear()
        assert proxy.all_calls() == {}
        assert proxy.calls("ep-1/sub", attempt=1) == []


def test_proxy_completions_fallback_and_length_mismatch() -> None:
    srv = _MockVLLMServer(mode="completions")
    try:
        with PolicyCaptureProxy(srv.root_url) as proxy:
            status, _ = _post_json(
                proxy.base_url,
                "/v1/completions",
                {"model": "qwen-base", "prompt": "hello"},
                headers={
                    "Authorization": f"Bearer {proxy.inbound_api_key}",
                    EPISODE_HEADER: "ep-cmpl",
                },
            )
            assert status == 200
            assert srv.seen[-1]["path"] == "/v1/completions"
            calls = proxy.calls("ep-cmpl")
            assert len(calls) == 1
            assert calls[0]["prompt_token_ids"] == [4, 5]
            assert calls[0]["completion_token_ids"] == [201, 202]
            assert calls[0]["logprobs"] == [-0.3, -0.4]
            assert calls[0]["finish_reason"] == "length"
    finally:
        srv.close()

    bad_srv = _MockVLLMServer(mode="chat")
    bad_srv.mismatch_lengths = True
    try:
        with PolicyCaptureProxy(bad_srv.url) as proxy:
            status, err = _post_json(
                proxy.base_url,
                "/v1/chat/completions",
                {"model": "qwen-7b", "messages": []},
                headers={
                    "Authorization": f"Bearer {proxy.inbound_api_key}",
                    EPISODE_HEADER: "ep-bad",
                },
            )
            assert status == 502
            assert err["error"]["code"] == "invalid_upstream_response"
            assert proxy.calls("ep-bad") == []
    finally:
        bad_srv.close()


def test_end_to_end_policy_relay_path_mode_through_capture_proxy(
    mock_vllm: _MockVLLMServer, tmp_path: Path
) -> None:
    call_file = tmp_path / "worlds" / "w0" / "simulation_call_execution_id"
    call_file.parent.mkdir(parents=True)
    call_file.write_text("ep-e2e/1\n1\n", encoding="utf-8")

    with PolicyCaptureProxy(mock_vllm.url) as proxy:
        relay = PolicyRelay(
            proxy.path_url, proxy.inbound_api_key, call_file, timeout=5, url_mode="path"
        )
        try:
            env = relay.environment()
            status, resp = _post_json(
                env["OPENAI_BASE_URL"],
                "/v1/chat/completions",
                {"model": "qwen-7b", "messages": [{"role": "user", "content": "t1"}]},
                headers={"Authorization": f"Bearer {env['OPENAI_API_KEY']}"},
            )
            assert status == 200
            assert resp["choices"][0]["message"]["content"] == "hi!"

            # Advance to attempt 2 in the call file
            call_file.write_text("ep-e2e/1\n2\n", encoding="utf-8")
            status2, _ = _post_json(
                env["OPENAI_BASE_URL"],
                "/v1/chat/completions",
                {"model": "qwen-7b", "messages": [{"role": "user", "content": "t2"}]},
                headers={"Authorization": f"Bearer {env['OPENAI_API_KEY']}"},
            )
            assert status2 == 200
        finally:
            relay.close()

        assert len(mock_vllm.seen) == 2
        assert all(req["path"] == "/v1/chat/completions" for req in mock_vllm.seen)
        assert len(proxy.calls("ep-e2e/1", attempt=1)) == 1
        assert len(proxy.calls("ep-e2e/1", attempt=2)) == 1


def test_join_path_b_rollouts_filters_ungraded_and_isolates_attempts(
    mock_vllm: _MockVLLMServer,
) -> None:
    with PolicyCaptureProxy(mock_vllm.url) as proxy:
        _post_json(
            proxy.base_url,
            "/fi/ep-a/1/v1/chat/completions",
            {"model": "m", "messages": []},
            headers={"Authorization": f"Bearer {proxy.inbound_api_key}"},
        )
        _post_json(
            proxy.base_url,
            "/fi/ep-a/2/v1/chat/completions",
            {"model": "m", "messages": []},
            headers={"Authorization": f"Bearer {proxy.inbound_api_key}"},
        )
        _post_json(
            proxy.base_url,
            "/fi/ep-ungraded/1/v1/chat/completions",
            {"model": "m", "messages": []},
            headers={"Authorization": f"Bearer {proxy.inbound_api_key}"},
        )

        episodes = [
            {
                "episode_id": "ep-a",
                "attempt_number": 1,
                "reward": 0.0,
                "grading": {"graded": True},
            },
            {
                "episode_id": "ep-a",
                "attempt_number": 2,
                "reward": 1.0,
                "grading": {"status": "graded"},
            },
            {
                "episode_id": "ep-ungraded",
                "attempt_number": 1,
                "reward": 1.0,
                "grading": {"graded": False, "status": "ungraded"},
            },
            {
                "episode_id": "ep-null-reward",
                "attempt_number": 1,
                "reward": None,
                "grading": {"graded": True},
                "model_calls": [
                    {
                        "prompt_token_ids": [9],
                        "completion_token_ids": [10],
                        "logprobs": [-0.5],
                    }
                ],
            },
            {
                "episode_id": "ep-inline",
                "attempt_number": 1,
                "reward": 0.5,
                "grading": {"graded": True},
                "model_calls": [
                    {
                        "prompt_token_ids": [7, 8],
                        "completion_token_ids": [11],
                        "logprobs": [-0.25],
                    }
                ],
            },
        ]

        batch = join_path_b_rollouts(episodes, proxy)
        assert batch == {
            "prompt_ids": [[1, 2, 3], [1, 2, 3], [7, 8]],
            "completion_ids": [[101, 102], [101, 102], [11]],
            "logprobs": [[-0.1, -0.2], [-0.1, -0.2], [-0.25]],
            "env_mask": [[1, 1], [1, 1], [1]],
            "rewards": [0.0, 1.0, 0.5],
        }


def test_join_path_b_rollouts_pad_rows_use_none_reward_not_zero() -> None:
    episodes = [
        {
            "episode_id": "ep-graded",
            "attempt_number": 1,
            "task_spec": "t1",
            "reward": 0.0,
            "grading": {"graded": True},
            "model_calls": [
                {
                    "prompt_token_ids": [1, 2],
                    "completion_token_ids": [3],
                    "logprobs": [-0.1],
                }
            ],
        },
        {
            "episode_id": "ep-ungraded",
            "attempt_number": 1,
            "task_spec": "t1",
            "reward": 0.0,
            "grading": {"graded": False},
            "model_calls": [
                {
                    "prompt_token_ids": [1, 2],
                    "completion_token_ids": [4],
                    "logprobs": [-0.2],
                }
            ],
        },
    ]
    batch = join_path_b_rollouts(episodes, expected_tasks=["t1", "t2"], trials=2)
    assert batch["rewards"] == [0.0, None, None, None]
    assert batch["env_mask"] == [[1], [0], [0], [0]]
    assert batch["prompt_ids"] == [[1, 2], [0], [0], [0]]
    assert batch["completion_ids"] == [[3], [0], [0], [0]]
    assert batch["logprobs"] == [[-0.1], [0.0], [0.0], [0.0]]


def test_path_b_rollout_func_polls_and_joins_with_proxy(
    mock_vllm: _MockVLLMServer,
) -> None:
    started: list[dict[str, Any]] = []
    polls = {"count": 0}

    with PolicyCaptureProxy(
        mock_vllm.url, public_url="https://tunnel.example"
    ) as proxy:

        def fake_start_run(
            environment: str,
            *,
            policy: Mapping[str, Any],
            tasks: list[str] | None = None,
            trials: int = 1,
        ) -> dict[str, Any]:
            started.append(
                {
                    "environment": environment,
                    "policy": dict(policy),
                    "tasks": tasks,
                    "trials": trials,
                }
            )
            # Simulate agent making a Path B model call during the run
            _post_json(
                proxy.base_url,
                "/fi/ep-run-1/1/v1/chat/completions",
                {"model": "qwen-7b", "messages": [{"role": "user", "content": "go"}]},
                headers={"Authorization": f"Bearer {proxy.inbound_api_key}"},
            )
            return {"run_id": "run-123", "state": "running"}

        def fake_run_episodes(run_id: str) -> dict[str, Any]:
            assert run_id == "run-123"
            polls["count"] += 1
            if polls["count"] == 1:
                return {"run_id": run_id, "state": "running", "episodes": []}
            return {
                "run_id": run_id,
                "state": "completed",
                "episodes": [
                    {
                        "episode_id": "ep-run-1",
                        "attempt_number": 1,
                        "task_spec": "task-1",
                        "reward": 1.0,
                        "grading": {"graded": True},
                    }
                ],
            }

        rollout_fn = path_b_rollout_func(
            "retail@retail_base",
            proxy,
            url_mode="path",
            poll_interval=0.0,
            sleep_fn=lambda _s: None,
            start_run_fn=fake_start_run,
            run_episodes_fn=fake_run_episodes,
        )
        batch = rollout_fn([{"task": "task-1"}], trainer=None)
        expected_path_url = "https://tunnel.example"

    assert len(started) == 1
    assert started[0] == {
        "environment": "retail@retail_base",
        "policy": {
            "base_url": expected_path_url,
            "api_key": proxy.inbound_api_key,
            "url_mode": "path",
        },
        "tasks": ["task-1"],
        "trials": 1,
    }
    assert polls["count"] == 2
    assert batch == {
        "prompt_ids": [[1, 2, 3]],
        "completion_ids": [[101, 102]],
        "logprobs": [[-0.1, -0.2]],
        "env_mask": [[1, 1]],
        "rewards": [1.0],
    }


def test_path_b_rollout_func_with_sdk_transport(mock_vllm: _MockVLLMServer) -> None:
    class _Transport:
        def __init__(self, proxy: PolicyCaptureProxy) -> None:
            self.proxy = proxy
            self.requests: list[tuple[str, str, Any]] = []

        def request(
            self,
            method: str,
            url: str,
            *,
            headers: Mapping[str, str],
            json_body: Any = None,
        ) -> tuple[int, Any]:
            del headers
            self.requests.append((method, url, json_body))
            if method == "POST" and url.endswith("/runs"):
                _post_json(
                    self.proxy.base_url,
                    "/fi/ep-sdk-1/1/v1/chat/completions",
                    {"model": "qwen-7b", "messages": []},
                    headers={"Authorization": f"Bearer {self.proxy.inbound_api_key}"},
                )
                return 201, {"run_id": "run-sdk-1", "state": "queued"}
            if method == "GET" and url.endswith("/runs/run-sdk-1/episodes?limit=500&offset=0"):
                return 200, {
                    "run_id": "run-sdk-1",
                    "state": "completed",
                    "episodes": [
                        {
                            "episode_id": "ep-sdk-1",
                            "attempt_number": 1,
                            "reward": 1.0,
                            "grading": {"status": "graded"},
                        }
                    ],
                }
            raise AssertionError(f"unexpected request {method} {url}")

        def stream(self, *args: Any, **kwargs: Any) -> Iterator[tuple[str, str]]:
            raise AssertionError("unused")

    with PolicyCaptureProxy(
        mock_vllm.url, public_url="https://tunnel.example"
    ) as proxy:
        transport = _Transport(proxy)
        rollout_fn = path_b_rollout_func(
            "retail@retail_base",
            proxy,
            url_mode="header",
            poll_interval=0.0,
            sleep_fn=lambda _s: None,
            base_url="https://rl.example/simulate/api/rl/v1",
            api_key="k",
            secret_key="s",
            transport=transport,
        )
        batch = rollout_fn(["task-a"])
        expected_url = "https://tunnel.example"

    assert transport.requests[0][1] == "https://rl.example/simulate/api/rl/v1/runs"
    assert transport.requests[0][2]["policy"] == {
        "base_url": expected_url,
        "api_key": proxy.inbound_api_key,
        "url_mode": "header",
    }
    assert (
        transport.requests[1][1]
        == "https://rl.example/simulate/api/rl/v1/runs/run-sdk-1/episodes?limit=500&offset=0"
    )
    assert batch["rewards"] == [1.0]
    assert batch["completion_ids"] == [[101, 102]]
    assert batch["env_mask"] == [[1, 1]]


def test_path_b_rollout_requires_https_and_bounds_records(
    mock_vllm: _MockVLLMServer,
) -> None:
    import pytest

    with PolicyCaptureProxy(mock_vllm.url, max_records=2) as proxy:
        with pytest.raises(ValueError, match="https://"):
            path_b_rollout_func("retail@retail_base", proxy)
        with pytest.raises(ValueError, match="https://"):
            path_b_rollout_func(
                "retail@retail_base",
                proxy,
                policy_base_url=proxy.url,
            )

        for idx in range(3):
            _post_json(
                proxy.base_url,
                f"/fi/ep-cap-{idx}/2.1/v1/chat/completions",
                {"model": "qwen-7b", "messages": []},
                headers={"Authorization": f"Bearer {proxy.inbound_api_key}"},
            )
        assert len(proxy.records()) == 2
        assert proxy.records()[0]["attempt_id"] == "2.1"


def test_join_path_b_rollouts_multiturn_env_mask_one_sample_per_episode() -> None:
    episodes = [
        {
            "episode_id": "ep-mt-exact",
            "attempt_number": 1,
            "reward": 1.0,
            "grading": {"graded": True},
            "model_calls": [
                {
                    "call_seq": 1,
                    "prompt_token_ids": [1, 2, 3],
                    "completion_token_ids": [10, 11],
                    "logprobs": [-0.1, -0.2],
                },
                {
                    "call_seq": 2,
                    # Exact prefix [1, 2, 3, 10, 11] + env obs [20, 21, 22]
                    "prompt_token_ids": [1, 2, 3, 10, 11, 20, 21, 22],
                    "completion_token_ids": [30, 31],
                    "logprobs": [-0.3, -0.4],
                },
            ],
        },
        {
            "episode_id": "ep-mt-nonprefix",
            "attempt_number": 1,
            "reward": 0.25,
            "grading": {"graded": True},
            "model_calls": [
                {
                    "call_seq": 1,
                    "prompt_ids": [4, 5],
                    "completion_ids": [40],
                    "logprobs": [-0.5],
                },
                {
                    "call_seq": 2,
                    # Diverges at index 2 (40 -> 99) + obs [50]
                    "prompt_ids": [4, 5, 99, 50],
                    "completion_ids": [60, 61],
                    "logprobs": [-0.6, -0.7],
                },
            ],
        },
    ]

    batch = join_path_b_rollouts(episodes)
    assert len(batch["prompt_ids"]) == 2
    # D3 fix: non-prefix turn 2 opens a new exact branch rather than splicing partial LCP.
    # join_path_b_rollouts (sync contract: one row per episode) picks the branch with the
    # most trainable tokens (call 2: 2 tokens > call 1: 1 token), preserving exact conditioning.
    assert batch == {
        "prompt_ids": [[1, 2, 3], [4, 5, 99, 50]],
        "completion_ids": [
            [10, 11, 20, 21, 22, 30, 31],
            [60, 61],
        ],
        "logprobs": [
            [-0.1, -0.2, 0.0, 0.0, 0.0, -0.3, -0.4],
            [-0.6, -0.7],
        ],
        "env_mask": [
            [1, 1, 0, 0, 0, 1, 1],
            [1, 1],
        ],
        "rewards": [1.0, 0.25],
    }
    for c_ids, lps, mask in zip(
        batch["completion_ids"], batch["logprobs"], batch["env_mask"], strict=True
    ):
        assert len(c_ids) == len(lps) == len(mask)


def test_path_b_rollout_func_uses_trainer_num_generations_and_repeated_prompts(
    mock_vllm: _MockVLLMServer,
) -> None:
    from types import SimpleNamespace

    started: list[dict[str, Any]] = []

    with PolicyCaptureProxy(
        mock_vllm.url, public_url="https://tunnel.example"
    ) as proxy:

        def fake_start_run(
            environment: str,
            *,
            policy: Mapping[str, Any],
            tasks: list[str] | None = None,
            trials: int = 1,
        ) -> dict[str, Any]:
            started.append({"tasks": tasks, "trials": trials})
            return {"run_id": f"run-{len(started)}", "state": "running"}

        def fake_run_episodes(run_id: str) -> dict[str, Any]:
            del run_id
            # Intentionally out of prompt order to verify task_spec ordering
            return {
                "state": "completed",
                "episodes": [
                    {
                        "episode_id": "ep-t2-0",
                        "task_spec": "t2",
                        "reward": 0.2,
                        "grading": {"graded": True},
                        "model_calls": [
                            {
                                "prompt_token_ids": [2],
                                "completion_token_ids": [20],
                                "logprobs": [-0.2],
                            }
                        ],
                    },
                    {
                        "episode_id": "ep-t1-0",
                        "task_spec": "t1",
                        "reward": 0.1,
                        "grading": {"graded": True},
                        "model_calls": [
                            {
                                "prompt_token_ids": [1],
                                "completion_token_ids": [10],
                                "logprobs": [-0.1],
                            }
                        ],
                    },
                    {
                        "episode_id": "ep-t2-1",
                        "task_spec": "t2",
                        "reward": 0.4,
                        "grading": {"graded": True},
                        "model_calls": [
                            {
                                "prompt_token_ids": [2],
                                "completion_token_ids": [21],
                                "logprobs": [-0.4],
                            }
                        ],
                    },
                    {
                        "episode_id": "ep-t1-1",
                        "task_spec": "t1",
                        "reward": 0.3,
                        "grading": {"graded": True},
                        "model_calls": [
                            {
                                "prompt_token_ids": [1],
                                "completion_token_ids": [11],
                                "logprobs": [-0.3],
                            }
                        ],
                    },
                ],
            }

        rollout_fn = path_b_rollout_func(
            "retail@retail_base",
            proxy,
            poll_interval=0.0,
            sleep_fn=lambda _s: None,
            start_run_fn=fake_start_run,
            run_episodes_fn=fake_run_episodes,
        )

        # Case 1: trainer.args.num_generations overrides trials and deduplicates prompts
        trainer = SimpleNamespace(args=SimpleNamespace(num_generations=2))
        batch_trainer = rollout_fn(
            [{"task": "t1"}, {"task": "t1"}, {"task": "t2"}, {"task": "t2"}],
            trainer=trainer,
        )
        assert started[-1] == {"tasks": ["t1", "t2"], "trials": 2}
        assert batch_trainer["rewards"] == [0.1, 0.3, 0.2, 0.4]
        assert batch_trainer["completion_ids"] == [[10], [11], [20], [21]]
        assert batch_trainer["env_mask"] == [[1], [1], [1], [1]]

        # Case 2: repeated prompts without trainer infers effective_trials = len(prompts) // len(tasks)
        batch_inferred = rollout_fn(["t1", "t1", "t2", "t2"], trainer=None)
        assert started[-1] == {"tasks": ["t1", "t2"], "trials": 2}
        assert batch_inferred["rewards"] == [0.1, 0.3, 0.2, 0.4]
        assert batch_inferred["completion_ids"] == [[10], [11], [20], [21]]


def test_make_path_b_rollout_func_forwards_sdk_options_without_typeerror(
    mock_vllm: _MockVLLMServer,
) -> None:
    from fi.alk.trainer_adapters.policy_capture import make_path_b_rollout_func

    class _Transport:
        def __init__(self, proxy: PolicyCaptureProxy) -> None:
            self.proxy = proxy
            self.requests: list[tuple[str, str, dict[str, str], Any]] = []

        def request(
            self,
            method: str,
            url: str,
            *,
            headers: Mapping[str, str],
            json_body: Any = None,
        ) -> tuple[int, Any]:
            self.requests.append((method, url, dict(headers), json_body))
            if method == "POST" and url.endswith("/runs"):
                _post_json(
                    self.proxy.base_url,
                    "/fi/ep-sdk-opts-1/1/v1/chat/completions",
                    {"model": "qwen-7b", "messages": []},
                    headers={"Authorization": f"Bearer {self.proxy.inbound_api_key}"},
                )
                return 201, {"run_id": "run-sdk-opts-1", "state": "queued"}
            if (
                method == "GET"
                and url.endswith("/runs/run-sdk-opts-1/episodes?limit=500&offset=0")
            ):
                return 200, {
                    "run_id": "run-sdk-opts-1",
                    "state": "completed",
                    "episodes": [
                        {
                            "episode_id": "ep-sdk-opts-1",
                            "attempt_number": 1,
                            "reward": 1.0,
                            "grading": {"status": "graded"},
                        }
                    ],
                }
            raise AssertionError(f"unexpected request {method} {url}")

        def stream(self, *args: Any, **kwargs: Any) -> Iterator[tuple[str, str]]:
            raise AssertionError("unused")

    with PolicyCaptureProxy(
        mock_vllm.url, public_url="https://tunnel.example"
    ) as proxy:
        transport = _Transport(proxy)
        rollout_fn = make_path_b_rollout_func(
            "retail@retail_base",
            proxy=proxy,
            poll_interval=0.0,
            sleep_fn=lambda _s: None,
            sdk_options={
                "idempotency_key": "idem-path-b-1",
                "base_url": "https://rl.example/simulate/api/rl/v1",
            },
            api_key="k",
            secret_key="s",
            transport=transport,
        )
        batch = rollout_fn(["task-a"])

    assert transport.requests[0][0] == "POST"
    assert transport.requests[0][2]["Idempotency-Key"] == "idem-path-b-1"
    assert transport.requests[1][0] == "GET"
    assert batch["rewards"] == [1.0]
    assert batch["completion_ids"] == [[101, 102]]
    assert batch["env_mask"] == [[1, 1]]


def test_path_b_unscored_and_missing_episodes_emit_pad_id_not_empty() -> None:
    episodes = [
        {
            "episode_id": "ep-graded",
            "attempt_number": 1,
            "task_spec": "t1",
            "reward": 1.0,
            "grading": {"graded": True},
            "model_calls": [
                {
                    "prompt_token_ids": [10, 11],
                    "completion_token_ids": [12, 13],
                    "logprobs": [-0.1, -0.2],
                }
            ],
        },
        {
            "episode_id": "ep-unscored",
            "attempt_number": 1,
            "task_spec": "t2",
            "reward": None,
            "grading": {"graded": False},
            "model_calls": [
                {
                    "prompt_token_ids": [10, 11],
                    "completion_token_ids": [14],
                    "logprobs": [-0.3],
                }
            ],
        },
    ]

    # t1 -> graded; t2 -> _emit_episode(ep) is False; t3 -> ep is None.
    batch = join_path_b_rollouts(
        episodes,
        expected_tasks=["t1", "t2", "t3"],
        trials=1,
        pad_id=42,
    )
    assert batch["rewards"] == [1.0, None, None]
    assert batch["prompt_ids"] == [[10, 11], [42], [42]]
    assert batch["completion_ids"] == [[12, 13], [42], [42]]
    assert batch["logprobs"] == [[-0.1, -0.2], [0.0], [0.0]]
    assert batch["env_mask"] == [[1, 1], [0], [0]]

    # Verify rollout_func resolves pad_id from trainer tokenizer (eos_token_id, else pad_token_id).
    class _TokEos:
        eos_token_id = 151643
        pad_token_id = 151645

    class _TokPadOnly:
        eos_token_id = None
        pad_token_id = 151645

    class _FakeTrainer:
        def __init__(self, tok: Any) -> None:
            self._tokenizer = tok

    rollout_fn = path_b_rollout_func(
        "retail@retail_base",
        policy_base_url="https://tunnel.example",
        policy_api_key="k",
        poll_interval=0.0,
        sleep_fn=lambda _s: None,
        start_run_fn=lambda *_a, **_kw: {"run_id": "run-pad-1"},
        run_episodes_fn=lambda _run_id: {
            "run_id": "run-pad-1",
            "state": "completed",
            "episodes": episodes,
        },
    )
    eos_batch = rollout_fn(["t1", "t2", "t3"], trainer=_FakeTrainer(_TokEos()))
    assert eos_batch["completion_ids"] == [[12, 13], [151643], [151643]]
    assert eos_batch["prompt_ids"] == [[10, 11], [151643], [151643]]
    assert eos_batch["logprobs"] == [[-0.1, -0.2], [0.0], [0.0]]
    assert eos_batch["env_mask"] == [[1, 1], [0], [0]]
    assert eos_batch["rewards"] == [1.0, None, None]

    pad_batch = rollout_fn(["t1", "t2", "t3"], trainer=_FakeTrainer(_TokPadOnly()))
    assert pad_batch["completion_ids"] == [[12, 13], [151645], [151645]]

    # Verify TRL's GRPO padding/collation handles the batch without crashing on empty sequences.
    torch = pytest.importorskip("torch")
    trl_utils = pytest.importorskip("trl.trainer.utils")
    padded_completions = trl_utils.pad(
        [torch.tensor(ids) for ids in eos_batch["completion_ids"]],
        padding_value=151643,
    )
    padded_logprobs = trl_utils.pad(
        [torch.tensor(lps) for lps in eos_batch["logprobs"]],
        padding_value=0.0,
    )
    padded_env_mask = trl_utils.pad(
        [torch.tensor(m) for m in eos_batch["env_mask"]],
        padding_value=0,
    )
    assert padded_completions.shape == (3, 2)
    assert padded_logprobs.shape == (3, 2)
    assert padded_env_mask.shape == (3, 2)

    from fi.alk.trainer_adapters.trl import rollout_reward_func

    assert rollout_reward_func(rewards=eos_batch["rewards"]) == [1.0, None, None]


def test_path_b_rollout_func_records_run_ids_and_last_run_id() -> None:
    started = iter(["run-first", "run-second"])

    rollout_fn = path_b_rollout_func(
        "retail@retail_base",
        policy_base_url="https://tunnel.example",
        policy_api_key="k",
        poll_interval=0.0,
        sleep_fn=lambda _s: None,
        start_run_fn=lambda *_a, **_kw: {"run_id": next(started)},
        run_episodes_fn=lambda run_id: {
            "run_id": run_id,
            "state": "completed",
            "episodes": [
                {
                    "episode_id": f"ep-{run_id}",
                    "attempt_number": 1,
                    "task_spec": "t1",
                    "reward": 1.0,
                    "grading": {"graded": True},
                    "model_calls": [
                        {
                            "prompt_token_ids": [1, 2],
                            "completion_token_ids": [3],
                            "logprobs": [-0.1],
                        }
                    ],
                }
            ],
        },
    )

    assert rollout_fn.run_ids == []
    assert rollout_fn.last_run_id is None

    rollout_fn(["t1"])
    assert rollout_fn.run_ids == ["run-first"]
    assert rollout_fn.last_run_id == "run-first"

    rollout_fn(["t1"])
    assert rollout_fn.run_ids == ["run-first", "run-second"]
    assert rollout_fn.last_run_id == "run-second"
