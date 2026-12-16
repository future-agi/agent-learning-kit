"""Unit tests for Track B1/B5/B7: branches_from_calls, streaming PolicyCaptureProxy, PathBGroups, Async TRL, Tinker Path B."""

from __future__ import annotations

import asyncio
import http.client
import json
import math
import random
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from fi.alk.trainer_adapters.path_b_groups import (
    PathBGroups,
    build_path_b_episode,
)
from fi.alk.trainer_adapters.policy_capture import (
    PolicyCaptureProxy,
    join_path_b_rollouts,
)
from fi.alk.trainer_adapters.tinker_path_b import (
    PARSE_ERROR_MASKED_METRIC_KEY,
    RecordingSamplingClient,
    TinkerPathB,
)
from fi.alk.trainer_adapters.tito import branches_from_calls
from fi.alk.trainer_adapters.trl_async import (
    FutureAgiAsyncRolloutLoop,
    compute_group_advantages,
    truncate_trace_end,
)

# ---------------------------------------------------------------------------
# branches_from_calls unit + randomized property tests (200 histories)
# ---------------------------------------------------------------------------


def test_branches_from_calls_compaction_auxiliary_constrained_incomplete_and_subagents() -> None:
    calls = [
        # Call 1 (main agent, tools=True)
        {
            "call_seq": 1,
            "prompt_token_ids": [1, 2],
            "completion_token_ids": [10, 11],
            "logprobs": [-0.1, -0.2],
            "complete": True,
            "has_tools": True,
            "constrained": False,
        },
        # Call 2 (interleaved sub-agent, unrelated prompt)
        {
            "call_seq": 2,
            "prompt_token_ids": [90, 91],
            "completion_token_ids": [92],
            "logprobs": [-0.5],
            "complete": True,
            "has_tools": True,
            "constrained": False,
        },
        # Call 3 (main agent continues call 1 with env obs [20])
        {
            "call_seq": 3,
            "prompt_token_ids": [1, 2, 10, 11, 20],
            "completion_token_ids": [12],
            "logprobs": [-0.3],
            "complete": True,
            "has_tools": True,
            "constrained": False,
        },
        # Call 4 (auxiliary title/compaction call: has_tools=False -> mask 0!)
        {
            "call_seq": 4,
            "prompt_token_ids": [500, 501],
            "completion_token_ids": [502, 503],
            "logprobs": [-0.4, -0.4],
            "complete": True,
            "has_tools": False,
            "constrained": False,
        },
        # Call 5 (constrained decoding call extending sub-agent -> mask 0!)
        {
            "call_seq": 5,
            "prompt_token_ids": [90, 91, 92, 93],
            "completion_token_ids": [94],
            "logprobs": [-0.6],
            "complete": True,
            "has_tools": True,
            "constrained": True,
        },
        # Call 6 (incomplete disconnected stream -> skipped!)
        {
            "call_seq": 6,
            "prompt_token_ids": [1, 2, 10, 11, 20, 12, 30],
            "completion_token_ids": [13],
            "logprobs": [-0.7],
            "complete": False,
            "has_tools": True,
            "constrained": False,
        },
        # Call 7 (post-compaction rewrite -> opens new exact row, never partial prefix!)
        {
            "call_seq": 7,
            "prompt_token_ids": [1, 2, 777, 778],
            "completion_token_ids": [779],
            "logprobs": [-0.8],
            "complete": True,
            "has_tools": True,
            "constrained": False,
        },
    ]

    rows = branches_from_calls(calls)
    assert len(rows) == 4

    # Row 0: main agent (call 1 + env obs [20] + call 3)
    assert rows[0].prompt_ids == [1, 2]
    assert rows[0].completion_ids == [10, 11, 20, 12]
    assert rows[0].mask == [1, 1, 0, 1]
    assert rows[0].logprobs == [-0.1, -0.2, 0.0, -0.3]

    # Row 1: sub-agent (call 2 + env obs [93] + constrained call 5 masked 0)
    assert rows[1].prompt_ids == [90, 91]
    assert rows[1].completion_ids == [92, 93, 94]
    assert rows[1].mask == [1, 0, 0]

    # Row 2: auxiliary call (all masked 0)
    assert rows[2].prompt_ids == [500, 501]
    assert rows[2].completion_ids == [502, 503]
    assert rows[2].mask == [0, 0]

    # Row 3: post-compaction new row (partial prefix [1,2] NOT spliced onto row 0!)
    assert rows[3].prompt_ids == [1, 2, 777, 778]
    assert rows[3].completion_ids == [779]
    assert rows[3].mask == [1]
    assert rows[3].logprobs == [-0.8]


def test_branches_from_calls_property_invariant_on_200_random_histories() -> None:
    """For 200 random histories with forks, rewrites, sub-agents, auxiliary/constrained/incomplete calls,
    EVERY mask-1 token sits after EXACTLY the tokens the model was conditioned on when it sampled it,
    with its exact recorded logprob."""
    rng = random.Random(20261216)
    for _trial in range(200):
        num_calls = rng.randint(1, 14)
        calls: list[dict[str, Any]] = []
        # Map (prefix_tuple, token_id) -> set of valid recorded logprobs from calls that sampled it
        expected_conditioning: dict[tuple[tuple[int, ...], int], set[float]] = {}
        live_histories: list[list[int]] = []

        episode_has_tools = rng.random() < 0.7
        for seq in range(1, num_calls + 1):
            mode = rng.choice(["extend", "fork_earlier", "rewrite_partial", "new_agent"])
            if not live_histories or mode == "new_agent":
                prompt = [rng.randint(1, 500) for _ in range(rng.randint(2, 6))]
            elif mode == "extend":
                base = rng.choice(live_histories)
                obs = [rng.randint(1, 500) for _ in range(rng.randint(0, 4))]
                prompt = list(base) + obs
            elif mode == "fork_earlier":
                base = rng.choice(live_histories)
                cut = rng.randint(1, max(1, len(base) - 1))
                prompt = list(base[:cut]) + [rng.randint(501, 999) for _ in range(rng.randint(1, 3))]
            else:  # rewrite_partial
                base = rng.choice(live_histories)
                prompt = list(base)
                idx = rng.randrange(len(prompt))
                prompt[idx] = prompt[idx] + 1000

            comp = [rng.randint(1, 500) for _ in range(rng.randint(1, 4))]
            lps = [round(rng.uniform(-5.0, -0.01), 4) for _ in comp]
            complete = rng.random() < 0.88
            has_tools = (rng.random() < 0.8) if episode_has_tools else False
            constrained = rng.random() < 0.15

            calls.append(
                {
                    "call_seq": seq,
                    "prompt_token_ids": prompt,
                    "completion_token_ids": comp,
                    "logprobs": lps,
                    "complete": complete,
                    "has_tools": has_tools,
                    "constrained": constrained,
                }
            )
            if complete:
                live_histories.append(prompt + comp)
                actual_has_tools = any(
                    c["has_tools"] for c in calls if c["complete"]
                )
                # Record exact conditioning for every sampled token of this call
                running = list(prompt)
                for tok, lp in zip(comp, lps, strict=True):
                    expected_conditioning.setdefault((tuple(running), tok), set()).add(lp)
                    running.append(tok)
                del actual_has_tools

        # Shuffle input order to also test sorting by call_seq
        shuffled = list(calls)
        rng.shuffle(shuffled)
        rows = branches_from_calls(shuffled)

        for row in rows:
            assert len(row.completion_ids) == len(row.logprobs) == len(row.mask)
            prefix = list(row.prompt_ids)
            for tok, lp, m in zip(
                row.completion_ids, row.logprobs, row.mask, strict=True
            ):
                if m == 1:
                    key = (tuple(prefix), tok)
                    assert key in expected_conditioning, (
                        f"mask-1 token {tok} conditioned on unseen prefix {prefix}"
                    )
                    assert lp in expected_conditioning[key]
                prefix.append(tok)


# ---------------------------------------------------------------------------
# PolicyCaptureProxy: streaming SSE (D1), /v1/responses (D2), sampling pins, GET calls
# ---------------------------------------------------------------------------


def _start_streaming_vllm() -> tuple[ThreadingHTTPServer, list[dict[str, Any]], str]:
    seen: list[dict[str, Any]] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args: object) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("content-length") or 0)
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            seen.append({"path": self.path, "body": body})

            if body.get("stream"):
                truncate = bool(body.get("_truncate"))
                chunks = [
                    {
                        "id": "cmpl-s1",
                        "model": body.get("model") or "qwen",
                        "prompt_token_ids": [1, 2, 3],
                        "choices": [
                            {
                                "index": 0,
                                "delta": {"role": "assistant", "content": "ok"},
                                "token_ids": [41],
                                "logprobs": {"content": [{"logprob": -0.15}]},
                            }
                        ],
                    },
                    {
                        "id": "cmpl-s1",
                        "model": body.get("model") or "qwen",
                        "choices": [
                            {
                                "index": 0,
                                "delta": {},
                                "token_ids": [42],
                                "logprobs": {"content": [{"logprob": -0.25}]},
                                "finish_reason": None if truncate else "stop",
                            }
                        ],
                    },
                ]
                raw = b"".join(f"data: {json.dumps(c)}\n\n".encode() for c in chunks)
                if not truncate:
                    raw += b"data: [DONE]\n\n"
                self.send_response(200)
                self.send_header("content-type", "text/event-stream")
                self.send_header("content-length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return

            resp = {
                "id": "cmpl-n1",
                "model": body.get("model") or "qwen",
                "prompt_token_ids": [1, 2, 3],
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "ok"},
                        "token_ids": [41, 42],
                        "logprobs": {"content": [{"logprob": -0.15}, {"logprob": -0.25}]},
                        "finish_reason": "stop",
                    }
                ],
            }
            raw = json.dumps(resp).encode("utf-8")
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, seen, f"http://127.0.0.1:{srv.server_address[1]}/v1"


def _req(
    base_url: str,
    method: str,
    path: str,
    *,
    body: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, bytes]:
    host_port = base_url.split("://", 1)[1]
    host, port = host_port.split(":")
    conn = http.client.HTTPConnection(host, int(port), timeout=5)
    hdrs = dict(headers or {})
    raw = b""
    if body is not None:
        raw = json.dumps(body).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    conn.request(method, path, body=raw if body is not None else None, headers=hdrs)
    ans = conn.getresponse()
    data = ans.read()
    status = ans.status
    conn.close()
    return status, data


def test_capture_proxy_streaming_matches_non_streaming_and_handles_responses_and_pins() -> None:
    srv, seen, vllm_url = _start_streaming_vllm()
    model_ver = {"v": 7}
    try:
        with PolicyCaptureProxy(
            vllm_url,
            served_model="qwen-served",
            sampling=lambda: {
                "temperature": 0.7,
                "top_p": 0.9,
                "top_k": 40,
                "model_version": model_ver["v"],
                "max_tokens": 2048,
            },
        ) as proxy:
            auth = {"Authorization": f"Bearer {proxy.inbound_api_key}"}

            # 1. Non-streaming chat call
            st, _ = _req(
                proxy.base_url,
                "POST",
                "/fi/ep-eq/1/v1/chat/completions",
                body={
                    "model": "harness-model",
                    "messages": [{"role": "user", "content": "hi"}],
                    "temperature": 0.0,  # overridden by pin!
                    "max_tokens": 32000,  # capped to 2048!
                    "presence_penalty": 0.5,  # stripped!
                    "frequency_penalty": 0.5,  # stripped!
                    "logit_bias": {"1": 5},  # stripped!
                    "min_p": 0.1,  # stripped!
                    "best_of": 3,  # stripped!
                    "tools": [{"type": "function", "function": {"name": "bash"}}],
                },
                headers=auth,
            )
            assert st == 200

            # 2. Streaming chat call (D1 fix)
            st2, sse_bytes = _req(
                proxy.base_url,
                "POST",
                "/fi/ep-eq/2/v1/chat/completions",
                body={
                    "model": "harness-model",
                    "stream": True,
                    "messages": [{"role": "user", "content": "hi"}],
                    "tools": [{"type": "function", "function": {"name": "bash"}}],
                },
                headers=auth,
            )
            assert st2 == 200
            assert b"data: [DONE]" in sse_bytes

            # Streamed and non-streamed rows have IDENTICAL tokens, logprobs, and flags!
            r_non = proxy.calls("ep-eq", "1")[0]
            r_str = proxy.calls("ep-eq", "2")[0]
            for key in (
                "prompt_token_ids",
                "completion_token_ids",
                "logprobs",
                "finish_reason",
                "complete",
                "has_tools",
                "constrained",
            ):
                assert r_non[key] == r_str[key], f"mismatch on {key}"
            assert r_str["complete"] is True
            assert r_str["has_tools"] is True
            assert r_str["constrained"] is False

            # Verify sampling pins applied on upstream request
            sent0 = seen[0]["body"]
            sent1 = seen[1]["body"]
            assert sent0["temperature"] == 0.7
            assert sent0["top_p"] == 0.9
            assert sent0["top_k"] == 40
            assert sent0["repetition_penalty"] == 1.0
            assert sent0["n"] == 1
            assert sent0["cache_salt"] == "v7"
            assert sent0["max_tokens"] == 2048
            assert isinstance(sent0["seed"], int)
            assert sent0["seed"] != sent1["seed"]
            for stripped in ("presence_penalty", "frequency_penalty", "logit_bias", "min_p", "best_of"):
                assert stripped not in sent0

            # 3. Truncated stream records complete=False
            st3, _ = _req(
                proxy.base_url,
                "POST",
                "/fi/ep-trunc/1/v1/chat/completions",
                body={
                    "model": "m",
                    "stream": True,
                    "_truncate": True,
                    "messages": [{"role": "user", "content": "hi"}],
                    "response_format": {"type": "json_object"},
                },
                headers=auth,
            )
            assert st3 == 200
            trunc_row = proxy.calls("ep-trunc", "1")[0]
            assert trunc_row["complete"] is False
            assert trunc_row["constrained"] is True

            # 4. /v1/responses protocol support (D2 fix — no 502!)
            st4, resp_raw = _req(
                proxy.base_url,
                "POST",
                "/fi/ep-resp/1/v1/responses",
                body={"model": "codex", "input": "say ok"},
                headers=auth,
            )
            assert st4 == 200
            resp_obj = json.loads(resp_raw)
            assert resp_obj["object"] == "response"
            assert resp_obj["output_text"] == "ok"
            assert len(proxy.calls("ep-resp", "1")) == 1

            # 5. GET /fi/<episode>/<attempt>/calls behind bearer token
            assert _req(proxy.base_url, "GET", "/fi/ep-eq/2/calls")[0] == 401
            st_get, calls_raw = _req(
                proxy.base_url, "GET", "/fi/ep-eq/2/calls", headers=auth
            )
            assert st_get == 200
            assert json.loads(calls_raw)["calls"] == proxy.calls("ep-eq", "2")
    finally:
        srv.shutdown()
        srv.server_close()


def test_join_path_b_rollouts_detects_capture_incomplete() -> None:
    srv, _seen, vllm_url = _start_streaming_vllm()
    try:
        with PolicyCaptureProxy(vllm_url) as proxy:
            auth = {"Authorization": f"Bearer {proxy.inbound_api_key}"}
            _req(
                proxy.base_url,
                "POST",
                "/fi/ep-inc/1/v1/chat/completions",
                body={"model": "m", "messages": [{"role": "user", "content": "hi"}]},
                headers=auth,
            )
            # Receipt says 2 policy calls, proxy captured only 1 -> capture_incomplete -> dropped!
            batch = join_path_b_rollouts(
                [
                    {
                        "episode_id": "ep-inc",
                        "attempt_number": 1,
                        "task_spec": "t1",
                        "reward": 1.0,
                        "policy_calls": 2,
                        "grading": {"graded": True},
                    }
                ],
                proxy,
                expected_tasks=["t1"],
                trials=1,
            )
            assert batch["rewards"] == [None]
            assert batch["env_mask"] == [[0]]
    finally:
        srv.shutdown()
        srv.server_close()


# ---------------------------------------------------------------------------
# PathBGroups, Async TRL, and Tinker Path B tests
# ---------------------------------------------------------------------------


def test_path_b_episode_drop_reasons_always_null_reward() -> None:
    sample_call = {
        "call_seq": 1,
        "prompt_token_ids": [1, 2],
        "completion_token_ids": [3, 4],
        "logprobs": [-0.1, -0.2],
        "complete": True,
        "has_tools": True,
        "constrained": False,
    }
    # 1. ungraded
    e1 = build_path_b_episode("t", {"reward": None, "grading": {"graded": False}}, [sample_call])
    assert e1.drop_reason == "ungraded" and e1.reward is None
    # 2. policy_not_called
    e2 = build_path_b_episode("t", {"reward": 1.0, "grading": {"graded": True}}, [])
    assert e2.drop_reason == "policy_not_called" and e2.reward is None
    # 3. capture_incomplete
    e3 = build_path_b_episode(
        "t", {"reward": 1.0, "policy_calls": 2, "grading": {"graded": True}}, [sample_call]
    )
    assert e3.drop_reason == "capture_incomplete" and e3.reward is None
    # 4. no_trainable_tokens (constrained call -> all mask=0)
    constrained_call = {**sample_call, "constrained": True}
    e4 = build_path_b_episode(
        "t", {"reward": 1.0, "policy_calls": 1, "grading": {"graded": True}}, [constrained_call]
    )
    assert e4.drop_reason == "no_trainable_tokens" and e4.reward is None
    # 5. valid graded episode
    e5 = build_path_b_episode(
        "t",
        {
            "reward": 1.0,
            "policy_calls": 1,
            "harness": "claude-code",
            "tool_calls": 3,
            "stop_reason": "completed",
            "grading": {"graded": True},
        },
        [sample_call],
    )
    assert e5.drop_reason is None and e5.reward == 1.0 and e5.harness == "claude-code" and e5.tool_calls == 3


def test_path_b_groups_shares_single_hosted_run_across_group_callers() -> None:
    starts: list[dict[str, Any]] = []

    def fake_start(env: str, **kwargs: Any) -> dict[str, Any]:
        starts.append({"env": env, **kwargs})
        return {"run_id": "run-g4"}

    def fake_episodes(run_id: str) -> dict[str, Any]:
        assert run_id == "run-g4"
        return {
            "state": "completed",
            "episodes": [
                {
                    "episode_id": f"ep-{i}",
                    "attempt_number": 1,
                    "reward": 1.0 if i < 2 else (0.0 if i == 2 else None),
                    "policy_calls": 1,
                    "grading": {"graded": i < 3},
                    "model_calls": [
                        {
                            "call_seq": 1,
                            "prompt_token_ids": [1, i],
                            "completion_token_ids": [10 + i],
                            "logprobs": [-0.2],
                            "complete": True,
                        }
                    ],
                }
                for i in range(4)
            ],
        }

    groups = PathBGroups(
        "endless-terminals",
        policy_base_url="https://tunnel.example",
        policy_api_key="tok",
        harness={"names": ["claude-code"]},
        start_run_fn=fake_start,
        run_episodes_fn=fake_episodes,
        sleep_fn=lambda _s: None,
    )

    async def _run() -> list[Any]:
        return await asyncio.gather(
            *(groups.rollout("task-1", group="g0", size=4) for _ in range(4))
        )

    results = asyncio.run(_run())
    assert len(starts) == 1
    assert starts[0]["trials"] == 4
    assert starts[0]["tasks"] == ["task-1"]
    assert starts[0]["harness"] == {"names": ["claude-code"]}
    assert [r.episode_id for r in results] == ["ep-0", "ep-1", "ep-2", "ep-3"]
    assert [r.reward for r in results] == [1.0, 1.0, 0.0, None]
    assert results[3].drop_reason == "ungraded"


def test_trl_async_loop_and_advantages_exclude_nulls() -> None:
    # Refuses lora_name
    with pytest.raises(ValueError, match="lora_name"):
        FutureAgiAsyncRolloutLoop(
            "endless-terminals", sampling={"temperature": 0.7}, lora_name="my-lora"
        )
    # Requires sampling pins when no proxy/groups given
    with pytest.raises(ValueError, match="sampling"):
        FutureAgiAsyncRolloutLoop("endless-terminals")

    # §11.1 advantage invariant: 2 pass, 2 fail, 4 nulls -> exact same advantages as group of 4!
    adv_mixed = compute_group_advantages([1.0, 1.0, 0.0, 0.0, None, float("nan"), None, None])
    adv_clean = compute_group_advantages([1.0, 1.0, 0.0, 0.0])
    assert adv_mixed[:4] == pytest.approx(adv_clean)
    assert adv_mixed[4:] == [0.0, 0.0, 0.0, 0.0]

    # End-only truncation keeps exact prefix
    row = branches_from_calls(
        [
            {
                "call_seq": 1,
                "prompt_token_ids": [1, 2, 3],
                "completion_token_ids": [10, 11, 12, 13],
                "logprobs": [-0.1, -0.2, -0.3, -0.4],
            }
        ]
    )[0]
    tr = truncate_trace_end(row, max_seq_len=5)
    assert tr.prompt_ids == [1, 2, 3]
    assert tr.completion_ids == [10, 11]
    assert tr.logprobs == [-0.1, -0.2]
    assert tr.mask == [1, 1]

    # Offline generate_one returns NaN on ungraded and supports reward_fn
    groups = PathBGroups(
        "endless-terminals",
        policy_base_url="https://tunnel.example",
        policy_api_key="tok",
        start_run_fn=lambda _env, **_kw: {"run_id": "r1"},
        run_episodes_fn=lambda _rid: {
            "state": "completed",
            "episodes": [
                {
                    "episode_id": "ep-ok",
                    "attempt_number": 1,
                    "reward": 1.0,
                    "grading": {"graded": True},
                    "model_calls": [
                        {
                            "call_seq": 1,
                            "prompt_token_ids": [1, 2],
                            "completion_token_ids": [3],
                            "logprobs": [-0.1],
                        }
                    ],
                },
                {"episode_id": "ep-bad", "attempt_number": 1, "reward": None, "grading": {"graded": False}},
            ],
        },
        sleep_fn=lambda _s: None,
    )
    loop = FutureAgiAsyncRolloutLoop(
        "endless-terminals",
        groups=groups,
        reward_fn=lambda ep: 0.75 if ep.reward == 1.0 else None,
    )

    async def _run() -> list[Any]:
        return await asyncio.gather(
            loop.generate_one("t1", group="g1", size=2),
            loop.generate_one("t1", group="g1", size=2),
        )

    r0, r1 = asyncio.run(_run())
    assert r0.reward == 0.75 and len(r0.turns) == 1
    assert math.isnan(r1.reward) and r1.turns == []


def test_tinker_path_b_recording_client_and_masked_ungraded() -> None:
    class _FakeTinkerClient:
        def sample(self, prompt_token_ids: list[int], **_kw: Any) -> dict[str, Any]:
            return {
                "completion_token_ids": [100, 101],
                "logprobs": [-0.2, -0.3],
                "finish_reason": "stop",
            }

    recorder = RecordingSamplingClient(_FakeTinkerClient())
    recorder.sample([1, 2, 3], episode_id="ep-tk-1", attempt_id="1", has_tools=True)
    assert len(recorder.calls("ep-tk-1", "1")) == 1

    tinker = TinkerPathB(
        "endless-terminals",
        sampling_client=recorder,
        policy_base_url="https://tunnel.example",
        policy_api_key="tok",
        start_run_fn=lambda _env, **_kw: {"run_id": "r-tk"},
        run_episodes_fn=lambda _rid: {
            "state": "completed",
            "episodes": [
                {
                    "episode_id": "ep-tk-1",
                    "attempt_number": 1,
                    "reward": 1.0,
                    "policy_calls": 1,
                    "grading": {"graded": True},
                },
                {
                    "episode_id": "ep-tk-2",
                    "attempt_number": 1,
                    "reward": None,
                    "grading": {"graded": False},
                },
            ],
        },
        sleep_fn=lambda _s: None,
    )

    async def _run() -> list[Any]:
        return await asyncio.gather(
            tinker.rollout_one("t1", group="g-tk", size=2),
            tinker.rollout_one("t1", group="g-tk", size=2),
        )

    (ep1, tr1), (ep2, tr2) = asyncio.run(_run())
    assert ep1.reward == 1.0 and len(tr1) == 1 and tr1[0].masked is False
    assert ep2.reward is None and tr2[0].masked is True and tr2[0].reward is None
    assert tr2[0].metrics[PARSE_ERROR_MASKED_METRIC_KEY] == 1.0


def test_sampling_pins_cap_max_completion_tokens_and_trl_tinker_guards() -> None:
    """P2-B3 & P2-B4: max_completion_tokens capped; trl_async requires pins on proxy=; Tinker masks NaN/inf."""
    from fi.alk.trainer_adapters.path_b_groups import PathBEpisode
    from fi.alk.trainer_adapters.policy_capture import _apply_sampling_pins
    from fi.alk.trainer_adapters.tinker_path_b import episode_to_tinker_transitions

    # P2-B3: max_completion_tokens is capped with the same max_tokens pin cap!
    payload: dict[str, Any] = {"max_tokens": 99999, "max_completion_tokens": 99999}
    _apply_sampling_pins(payload, {"temperature": 0.7, "max_tokens": 1024})
    assert payload["max_tokens"] == 1024
    assert payload["max_completion_tokens"] == 1024

    # P2-B4: FutureAgiAsyncRolloutLoop refuses proxy= configured without sampling pins
    class _FakeUnpinnedProxy:
        _sampling = None

    with pytest.raises(ValueError, match="sampling"):
        FutureAgiAsyncRolloutLoop(
            "endless-terminals",
            proxy=_FakeUnpinnedProxy(),  # type: ignore[arg-type]
        )

    # P2-B4: TinkerPathB treats NaN and inf from reward_fn as None (ungraded/masked)
    ep = PathBEpisode(
        task="t1",
        harness="opencode",
        reward=1.0,
        rows=branches_from_calls(
            [
                {
                    "call_seq": 1,
                    "prompt_token_ids": [1, 2],
                    "completion_token_ids": [3],
                    "logprobs": [-0.1],
                }
            ]
        ),
        tool_calls=0,
        stop_reason="completed",
        drop_reason=None,
        episode_id="ep-nan",
        attempt_id="1",
    )
    for bad_val in (float("nan"), float("inf"), float("-inf")):
        transitions = episode_to_tinker_transitions(ep, reward_fn=lambda _e, v=bad_val: v)
        assert len(transitions) == 1
        assert transitions[0].masked is True
        assert transitions[0].reward is None
        assert transitions[0].metrics[PARSE_ERROR_MASKED_METRIC_KEY] == 1.0
