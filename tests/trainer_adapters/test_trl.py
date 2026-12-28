"""Unit tests for TRL environment_factory tool exposure and identifier sanitization."""

from __future__ import annotations

import json
import keyword
import sys
import types
import warnings
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterator, Mapping

import pytest

_HARNESS_TESTS = str(Path(__file__).resolve().parents[1] / "harness")
if _HARNESS_TESTS not in sys.path:
    sys.path.insert(0, _HARNESS_TESTS)

from trainer_fakes import KEYS, TERMINAL, Service, ok  # noqa: E402

from fi.alk.trainer import TrainerError  # noqa: E402
from fi.alk.trainer_adapters import SessionGate  # noqa: E402
from fi.alk.trainer_adapters._core import Dropped, RunStopped  # noqa: E402
from fi.alk.trainer_adapters.trl import environment_factory  # noqa: E402

ENV = "retail@retail_base"


@pytest.fixture(autouse=True)
def _fresh_gate():
    SessionGate._reset_for_tests()
    yield
    SessionGate._reset_for_tests()


def _install(monkeypatch, name: str, **attrs: Any) -> None:
    module = types.ModuleType(name)
    module.__dict__.update(attrs)
    monkeypatch.setitem(sys.modules, name, module)


class _FakeTransport:
    """Minimal in-process transport simulating the trainer front door."""

    def __init__(
        self,
        *,
        tools: list[dict[str, Any]] | None = None,
        terminal_tool: str = "end_conversation",
        reward: float = 1.0,
    ) -> None:
        self.terminal_tool = terminal_tool
        self.reward = reward
        self.tools = tools or [
            {
                "name": "refund",
                "description": "Refund an order.",
                "input_schema": {
                    "type": "object",
                    "properties": {"order_id": {"type": "string"}},
                    "required": ["order_id"],
                },
            },
            {
                "name": terminal_tool,
                "description": "End the conversation.",
                "input_schema": {},
            },
        ]
        self.called_tools: list[tuple[str, dict[str, Any]]] = []

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str],
        json_body: Any = None,
    ) -> tuple[int, Any]:
        del method, headers, json_body
        if url.endswith("/prompt"):
            return 200, [{"type": "text", "text": "Help the user."}]
        if url.endswith("/task_tools") or "/task_tools?" in url:
            body: dict[str, Any] = {
                "tools": self.tools,
                "terminal_tool": {"name": self.terminal_tool},
            }
            if "format=openai" in url:
                body["speech_tool"] = None
            return 200, body
        if url.endswith("/tasks"):
            return 200, {"tasks": ["t1"]}
        return 200, {"sid": "sid-1"}

    def stream(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str],
        json_body: Any = None,
    ) -> Iterator[tuple[str, str]]:
        del method, headers
        if url.endswith("/create_session"):
            yield ("task_id", "sid-1")
            return
        name = str(json_body["name"])
        args = dict(json_body.get("input") or {})
        self.called_tools.append((name, args))
        if name == self.terminal_tool:
            payload = {
                "ok": True,
                "output": {
                    "blocks": [{"type": "text", "text": json.dumps({"ended": True})}],
                    "metadata": {
                        "futureagi_grading": {"graded": True, "status": "passed"}
                    },
                    "reward": self.reward,
                    "finished": True,
                },
            }
        else:
            payload = {
                "ok": True,
                "output": {
                    "blocks": [
                        {
                            "type": "text",
                            "text": json.dumps({"tool": name, "args": args}),
                        }
                    ],
                    "metadata": None,
                    "reward": None,
                    "finished": False,
                },
            }
        yield ("end", json.dumps(payload))


_KEYS = {
    "base_url": "https://example.invalid",
    "api_key": "k",
    "secret_key": "s",
    "keepalive_seconds": None,
}


def test_environment_factory_exposes_terminal_tool_and_grades_rollout() -> None:
    transport = _FakeTransport(reward=1.0)
    EnvClass = environment_factory(
        "retail@base",
        tools=None,
        transport=transport,
        **_KEYS,
    )

    assert hasattr(EnvClass, "end_conversation")
    assert callable(EnvClass.end_conversation)
    assert EnvClass.end_conversation.__name__ == "end_conversation"

    env = EnvClass()
    prompt = env.reset(task="t1")
    assert prompt == "Help the user."

    refund_obs = json.loads(env.refund(order_id="ORD-1"))
    assert refund_obs == {"tool": "refund", "args": {"order_id": "ORD-1"}}

    end_obs = json.loads(env.end_conversation())
    assert end_obs == {"ended": True}
    assert env._ended is True

    reward = env.get_reward()
    assert reward == 1.0
    assert transport.called_tools == [
        ("refund", {"order_id": "ORD-1"}),
        ("end_conversation", {}),
    ]


def test_environment_factory_sanitizes_non_identifier_tool_names() -> None:
    tools = [
        {
            "name": "orders.get",
            "description": "Fetch an order.",
            "input_schema": {
                "type": "object",
                "properties": {"order_id": {"type": "string"}},
                "required": ["order_id"],
            },
        },
        {
            "name": "orders_get",
            "description": "Colliding identifier.",
            "input_schema": {},
        },
        {
            "name": "issue-refund",
            "description": "Issue a refund.",
            "input_schema": {
                "type": "object",
                "properties": {"amount": {"type": "number"}},
                "required": ["amount"],
            },
        },
        {"name": "class", "input_schema": {}},
        {"name": "123check", "input_schema": {}},
        {"name": "reset", "input_schema": {}},
    ]
    transport = _FakeTransport(tools=tools)
    EnvClass = environment_factory(
        "retail@base",
        tools=tools,
        transport=transport,
        **_KEYS,
    )

    for attr in (
        "orders_get",
        "orders_get_2",
        "issue_refund",
        "class_",
        "tool_123check",
        "reset_2",
    ):
        assert attr.isidentifier() and not keyword.iskeyword(attr)
        assert not attr.startswith("_")
        assert hasattr(EnvClass, attr)

    env = EnvClass()
    env.reset(task="t1")

    assert json.loads(env.orders_get(order_id="ORD-9")) == {
        "tool": "orders.get",
        "args": {"order_id": "ORD-9"},
    }
    assert json.loads(env.orders_get_2()) == {"tool": "orders_get", "args": {}}
    assert json.loads(env.issue_refund(amount=12.5)) == {
        "tool": "issue-refund",
        "args": {"amount": 12.5},
    }
    assert json.loads(env.class_()) == {"tool": "class", "args": {}}
    assert json.loads(env.tool_123check()) == {"tool": "123check", "args": {}}
    assert json.loads(env.reset_2()) == {"tool": "reset", "args": {}}
    assert env.get_reward() == 1.0


def test_trl_parallel_round_prefetch_and_get_reward_proves_concurrency() -> None:
    """12 episodes with 0.2s boot + 0.2s grade run concurrently in ~0.4-0.6s instead of >= 4.8s."""
    import threading
    import time

    from fi.alk.trainer_adapters import trl

    class _TimedService(Service):
        def __init__(self, *, boot_delay: float, grade_delay: float) -> None:
            super().__init__(reward=1.0)
            self._boot_delay = boot_delay
            self._grade_delay = grade_delay
            self._lock = threading.Lock()

        def stream(self, method, url, *, headers, json_body=None):
            if url.endswith("/create_session"):
                time.sleep(self._boot_delay)
                with self._lock:
                    self.sessions += 1
                    sid = f"sid-{self.sessions}"
                yield "task_id", sid
                return
            if json_body and json_body.get("name") == TERMINAL:
                time.sleep(self._grade_delay)
            yield from super().stream(method, url, headers=headers, json_body=json_body)

    svc = _TimedService(boot_delay=0.2, grade_delay=0.2)
    tools = [
        {
            "name": "refund",
            "description": "Refund an order.",
            "input_schema": {
                "type": "object",
                "properties": {"order_id": {"type": "string"}},
            },
        },
        {"name": TERMINAL, "description": "End.", "input_schema": {}},
    ]
    Env = trl.environment_factory(
        ENV, tools=tools, transport=svc, keepalive_seconds=None, **KEYS
    )
    tasks = ["h1", "h2", "h3"] * 4
    envs = [Env() for _ in tasks]

    started = time.monotonic()
    Env.prefetch(tasks)
    prompts = [env.reset(task=task) for env, task in zip(envs, tasks, strict=True)]
    assert all(p is not None and "Refund order" in p for p in prompts)
    assert Env.gate.peak == 12
    for env in envs:
        assert json.loads(env._call("refund", {"order_id": "ORD-1"})) == {
            "refunded": True
        }
    rewards = [env.get_reward() for env in envs]
    elapsed = time.monotonic() - started

    assert rewards == [1.0] * 12
    assert Env.gate.active == 0
    assert elapsed < 1.5, (
        f"expected concurrent ~0.4-0.6s, took {elapsed:.2f}s (sequential >= 4.8s)"
    )


def test_trl_parallel_get_reward_without_prefetch_proves_concurrency() -> None:
    """Zero-notebook-change path: get_reward() alone grades all active episodes concurrently."""
    import time

    from fi.alk.trainer_adapters import trl

    class _TimedGradeService(Service):
        def __init__(self, *, grade_delay: float) -> None:
            super().__init__(reward=1.0)
            self._grade_delay = grade_delay

        def stream(self, method, url, *, headers, json_body=None):
            if json_body and json_body.get("name") == TERMINAL:
                time.sleep(self._grade_delay)
            yield from super().stream(method, url, headers=headers, json_body=json_body)

    svc = _TimedGradeService(grade_delay=0.2)
    Env = trl.environment_factory(
        ENV, tools=[], transport=svc, keepalive_seconds=None, **KEYS
    )
    envs = [Env() for _ in range(8)]
    for i, env in enumerate(envs):
        assert env.reset(task=f"h{i}") is not None

    started = time.monotonic()
    rewards = [env.get_reward() for env in envs]
    elapsed = time.monotonic() - started

    assert rewards == [1.0] * 8
    assert Env.gate.active == 0
    assert elapsed < 0.8, (
        f"expected concurrent get_reward ~0.2-0.3s, took {elapsed:.2f}s (sequential >= 1.6s)"
    )


def test_trl_prefetch_past_cap_enforces_limit_and_close_round_cleans_up() -> None:
    from fi.alk.trainer_adapters import trl

    svc = Service(reward=1.0)
    Env = trl.environment_factory(
        ENV,
        tools=[],
        transport=svc,
        keepalive_seconds=None,
        max_concurrent_sessions=4,
        **KEYS,
    )
    Env.prefetch(["h1"] * 5)
    opened = [Env() for _ in range(4)]
    for env in opened:
        assert env.reset(task="h1") is not None
    assert Env.gate.active == 4

    with pytest.raises(TrainerError) as over_cap:
        Env().reset(task="h1")
    assert over_cap.value.code == "max_concurrent_sessions_exceeded"

    Env.close_round()
    assert Env.gate.active == 0


def test_trl_prefetch_handles_drops_and_cancellation_cleanly() -> None:
    from fi.alk.trainer_adapters import trl

    svc = Service(reward=1.0)
    svc.refuse["/prompt"] = (410, {"error": "session_expired", "message": "idle"})
    Env = trl.environment_factory(
        ENV, tools=[], transport=svc, keepalive_seconds=None, **KEYS
    )
    Env.prefetch(["h1", "h2"])
    env1 = Env()
    assert env1.reset(task="h1") is None
    assert env1.dropped == Dropped("session_expired")
    assert env1.get_reward() is None
    Env.close_round()
    assert Env.gate.active == 0

    svc.refuse.clear()
    svc.refuse["/prompt"] = (410, {"error": "session_cancelled"})
    Env.prefetch(["h1", "h2"])
    with pytest.raises(RunStopped):
        Env().reset(task="h1")
    Env.close_round()
    assert Env.gate.active == 0


def test_trl_default_grpo_trainer_runs_all_three_phases_concurrently(
    monkeypatch,
) -> None:
    """Default ``trl.GRPOTrainer`` wrapper wires ``rollout_func`` so boot + tool loop + grading all run concurrently."""
    import threading
    import time

    class _FakeTokenizer:
        eos_token_id = 99
        pad_token_id = 0

        def apply_chat_template(self, conversation, **_kwargs):
            text = json.dumps(conversation)
            return {"input_ids": [1, 2, len(text) % 50 + 10]}

    class _FakeBaseGRPOTrainer:
        def __init__(
            self,
            *,
            model=None,
            args=None,
            train_dataset=None,
            environment_factory=None,
            rollout_func=None,
            reward_funcs=None,
            processing_class=None,
        ):
            self.model = model
            self.args = args
            self.train_dataset = train_dataset
            self.environment_factory = environment_factory
            self.rollout_func = rollout_func
            self.reward_funcs = list(reward_funcs or [])
            self.processing_class = processing_class or _FakeTokenizer()
            self._tokenizer = self.processing_class
            self.chat_template = None
            self.chat_template_kwargs = {}
            self.max_completion_length = 64
            self.max_tool_calling_iterations = 4
            self._turn_calls = 0

        def _generate_single_turn(self, prompt_ids, _images, _mm, num_generations=1):
            assert num_generations == 1
            self._turn_calls += 1
            if self._turn_calls == 1:
                ids = [[10, 11] for _ in prompt_ids]
                lps = [[-0.1, -0.2] for _ in prompt_ids]
            else:
                ids = [[12, 99] for _ in prompt_ids]
                lps = [[-0.3, -0.4] for _ in prompt_ids]
            return ids, lps, None

        def _parse_response(self, _tokenizer, ids, **_kwargs):
            if ids == [10, 11]:
                return {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "type": "function",
                            "function": {
                                "name": "refund",
                                "arguments": {"order_id": "ORD-1"},
                            },
                        }
                    ],
                }
            return {"role": "assistant", "content": "done"}

        def _get_tool_suffix_ids(self, _tool_messages):
            return [20, 21, 22]

        def _generate_and_score_completions(self, inputs):
            assert self.rollout_func is not None
            assert self.environment_factory is None
            prompts = [x["prompt"] for x in inputs]
            out = self.rollout_func(prompts, self)
            rewards = self.reward_funcs[0](
                prompts=prompts,
                completions=None,
                completion_ids=out["completion_ids"],
                rewards=out["rewards"],
            )
            return {**out, "calculated_rewards": rewards}

    _install(monkeypatch, "trl", GRPOTrainer=_FakeBaseGRPOTrainer)

    class _ThreePhaseService(Service):
        def __init__(self, *, delay: float) -> None:
            super().__init__(reward=1.0)
            self._delay = delay
            self._lock = threading.Lock()

        def stream(self, method, url, *, headers, json_body=None):
            if url.endswith("/create_session"):
                time.sleep(self._delay)
                with self._lock:
                    self.sessions += 1
                    sid = f"sid-{self.sessions}"
                yield "task_id", sid
                return
            if json_body and json_body.get("name") in ("refund", TERMINAL):
                time.sleep(self._delay)
            yield from super().stream(method, url, headers=headers, json_body=json_body)

    from fi.alk.trainer_adapters.trl import GRPOTrainer, environment_factory

    svc = _ThreePhaseService(delay=0.2)
    tools = [
        {
            "name": "refund",
            "description": "Refund an order.",
            "input_schema": {
                "type": "object",
                "properties": {"order_id": {"type": "string"}},
            },
        },
        {"name": TERMINAL, "description": "End.", "input_schema": {}},
    ]
    Env = environment_factory(
        ENV, tools=tools, transport=svc, keepalive_seconds=None, **KEYS
    )
    trainer = GRPOTrainer(model="fake", environment_factory=Env)
    batch = [
        {"prompt": [{"role": "user", "content": ""}], "task": f"h{i % 3}"}
        for i in range(12)
    ]

    started = time.monotonic()
    result = trainer._generate_and_score_completions(batch)
    elapsed = time.monotonic() - started

    assert result["calculated_rewards"] == [1.0] * 12
    assert result["completion_ids"] == [[10, 11, 20, 21, 22, 12, 99]] * 12
    # What cut each row off travels with the batch the trainer keeps: here nothing did.
    assert trainer.last_rollout["alk_truncated"] == [None] * 12
    assert result["env_mask"] == [[1, 1, 0, 0, 0, 1, 1]] * 12
    assert result["logprobs"] == [[-0.1, -0.2, 0.0, 0.0, 0.0, -0.3, -0.4]] * 12
    assert Env.gate.peak == 12
    assert Env.gate.active == 0
    assert elapsed < 1.8, (
        f"expected 3-phase concurrent ~0.6-0.9s, took {elapsed:.2f}s (sequential >= 7.2s)"
    )


def test_trl_rollout_func_handles_drops_and_fatal_cleanup() -> None:
    from fi.alk.trainer_adapters.trl import make_rollout_func

    class _MinimalTok:
        eos_token_id = 99
        pad_token_id = 0

        def apply_chat_template(self, conversation, **_kwargs):
            return {"input_ids": [1, len(conversation)]}

    class _FakeTrainer:
        processing_class = _MinimalTok()
        _tokenizer = processing_class
        chat_template = None
        chat_template_kwargs: dict[str, Any] = {}
        max_completion_length = 32
        max_tool_calling_iterations = 2
        _alk_batch_inputs = [
            {"prompt": [{"role": "user", "content": ""}], "task": "h1"},
            {"prompt": [{"role": "user", "content": ""}], "task": "h2"},
        ]

        def _generate_single_turn(self, prompt_ids, _images, _mm, num_generations=1):
            return (
                [[10, 99] for _ in prompt_ids],
                [[-0.1, -0.2] for _ in prompt_ids],
                None,
            )

        def _parse_response(self, _tok, _ids, **_kwargs):
            return {"role": "assistant", "content": "", "tool_calls": []}

    # 1. One episode drops at prompt, other succeeds.
    svc = Service(reward=1.0)
    orig_req = svc.request
    calls = {"prompt": 0}

    def drop_first_prompt(method, url, **kwargs):
        if url.endswith("/prompt"):
            calls["prompt"] += 1
            if calls["prompt"] == 1:
                return 410, {"error": "session_expired", "message": "idle"}
        return orig_req(method, url, **kwargs)

    svc.request = drop_first_prompt  # type: ignore[method-assign]
    Env = environment_factory(
        ENV, tools=[], transport=svc, keepalive_seconds=None, **KEYS
    )
    rollout = make_rollout_func(Env)
    out = rollout([r["prompt"] for r in _FakeTrainer._alk_batch_inputs], _FakeTrainer())
    assert out["rewards"] == [None, 1.0]
    assert out["env_mask"] == [[0], [1, 1]]
    assert Env.gate.active == 0

    # 2. Fatal error cleans up all sessions via close_round().
    svc.refuse["/prompt"] = (410, {"error": "session_cancelled"})
    with pytest.raises(RunStopped):
        rollout([r["prompt"] for r in _FakeTrainer._alk_batch_inputs], _FakeTrainer())
    assert Env.gate.active == 0


def test_trl_rollout_mark_does_not_overwrite_a_dataset_truncated_column() -> None:
    """TRL copies every extra rollout key onto the dataset rows, so our mark must not share a column's name."""
    from fi.alk.trainer_adapters.trl import make_rollout_func

    class _Tok:
        eos_token_id = 99
        pad_token_id = 0

        def apply_chat_template(self, conversation, **_kwargs):
            return {"input_ids": [1, 2]}

    class _Trainer:
        processing_class = _Tok()
        _tokenizer = processing_class
        chat_template = None
        chat_template_kwargs: dict[str, Any] = {}
        max_completion_length = 32
        max_tool_calling_iterations = 2
        _alk_batch_inputs = [
            {"prompt": [{"role": "user", "content": ""}], "task": "h1", "truncated": "mine-0"},
            {"prompt": [{"role": "user", "content": ""}], "task": "h2", "truncated": "mine-1"},
        ]

        def _generate_single_turn(self, prompt_ids, _images, _mm, num_generations=1):
            return [[10, 99] for _ in prompt_ids], [[-0.1, -0.2] for _ in prompt_ids], None

        def _parse_response(self, _tok, _ids, **_kwargs):
            return {"role": "assistant", "content": "", "tool_calls": []}

    Env = environment_factory(ENV, tools=[], transport=Service(reward=1.0), keepalive_seconds=None, **KEYS)
    rows = [dict(row) for row in _Trainer._alk_batch_inputs]
    out = make_rollout_func(Env)([row["prompt"] for row in rows], _Trainer())

    # TRL's merge of extra rollout keys into each row, before it calls the reward functions.
    for key, values in out.items():
        if key not in ("prompt_ids", "completion_ids", "logprobs"):
            for row, value in zip(rows, values):
                row[key] = value

    assert [row["truncated"] for row in rows] == ["mine-0", "mine-1"]
    assert [row["alk_truncated"] for row in rows] == [None, None]


def test_trl_rollout_func_routes_plain_text_to_speech_tool_and_continues() -> None:
    """Plain-text reply mid-episode is sent to speech_tool (``say``), uses user suffix, and omits trailing suffix on end."""
    from fi.alk.trainer_adapters.trl import make_rollout_func

    class _SpeechService(Service):
        def __init__(self) -> None:
            super().__init__(reward=1.0)
            self.say_messages: list[str] = []

        def request(self, method, url, *, headers, json_body=None):
            status, body = super().request(
                method, url, headers=headers, json_body=json_body
            )
            if "/task_tools" in url and isinstance(body, dict):
                say_spec = {
                    "name": "say",
                    "description": "Speak to the customer.",
                    "input_schema": {
                        "type": "object",
                        "properties": {"message": {"type": "string"}},
                        "required": ["message"],
                    },
                }
                if "?format=openai" in url:
                    body["speech_tool"] = {"name": "say"}
                    body["tools"] = [
                        *body["tools"],
                        {
                            "type": "function",
                            "function": {
                                "name": "say",
                                "description": "Speak to the customer.",
                                "parameters": say_spec["input_schema"],
                            },
                        },
                    ]
                else:
                    body["tools"] = [say_spec, *body["tools"]]
            return status, body

        def stream(self, method, url, *, headers, json_body=None):
            if json_body and json_body.get("name") == "say":
                self.calls.append((url, json_body))
                msg = (json_body.get("input") or {}).get("message", "")
                self.say_messages.append(msg)
                if "All set" in msg:
                    yield "end", json.dumps(self.terminal())
                else:
                    yield "end", json.dumps(ok("My order is ORD-1.", finished=False))
                return
            yield from super().stream(method, url, headers=headers, json_body=json_body)

    class _MinimalTok:
        eos_token_id = 99
        pad_token_id = 0

        def apply_chat_template(self, conversation, **_kwargs):
            return {"input_ids": [1, len(conversation)]}

        def decode(self, ids, **_kwargs):
            if ids == [10]:
                return "Could you share your order number?"
            if ids == [12]:
                return "<think>reasoning only</think>"
            return ""

    class _FakeTrainer:
        processing_class = _MinimalTok()
        _tokenizer = processing_class
        chat_template = None
        chat_template_kwargs: dict[str, Any] = {}
        max_completion_length = 64
        max_tool_calling_iterations = 6
        _alk_batch_inputs = [
            {"prompt": [{"role": "user", "content": ""}], "task": "h1"},
            {"prompt": [{"role": "user", "content": ""}], "task": "h2"},
        ]

        def __init__(self) -> None:
            self.turn = 0
            self.batch_sizes: list[int] = []
            self.user_suffix_msgs: list[list[dict[str, Any]]] = []

        def _generate_single_turn(self, prompt_ids, _images, _mm, num_generations=1):
            assert num_generations == 1
            self.turn += 1
            self.batch_sizes.append(len(prompt_ids))
            if self.turn == 1:
                return [[10] for _ in prompt_ids], [[-0.1] for _ in prompt_ids], None
            if self.turn == 2:
                return [[11] for _ in prompt_ids], [[-0.2] for _ in prompt_ids], None
            return [[13] for _ in prompt_ids], [[-0.3] for _ in prompt_ids], None

        def _parse_response(self, _tokenizer, ids, **_kwargs):
            if ids == [10]:
                return {
                    "role": "assistant",
                    "content": "Could you share your order number?",
                    "tool_calls": [],
                }
            if ids == [11]:
                return {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "type": "function",
                            "function": {
                                "name": "refund",
                                "arguments": {"order_id": "ORD-1"},
                            },
                        }
                    ],
                }
            if ids == [13]:
                return {
                    "role": "assistant",
                    "content": "All set, refunded!",
                    "tool_calls": [],
                }
            return {"role": "assistant", "content": "", "tool_calls": []}

        def _get_tool_suffix_ids(self, _tool_messages):
            return [20, 21]

        def _get_user_suffix_ids(self, user_messages):
            self.user_suffix_msgs.append(user_messages)
            return [30, 31]

    svc = _SpeechService()
    Env = environment_factory(ENV, transport=svc, keepalive_seconds=None, **KEYS)
    assert Env._speech_tool == "say"
    trainer = _FakeTrainer()
    rollout = make_rollout_func(Env)
    out = rollout([r["prompt"] for r in _FakeTrainer._alk_batch_inputs], trainer)

    assert trainer.turn == 3
    assert trainer.batch_sizes == [2, 2, 2]
    assert svc.say_messages == [
        "Could you share your order number?",
        "Could you share your order number?",
        "All set, refunded!",
        "All set, refunded!",
    ]
    assert all(m[0]["role"] == "user" for m in trainer.user_suffix_msgs)
    assert out["rewards"] == [1.0, 1.0]
    # Ended episode does NOT append trailing suffix after final turn [13].
    assert out["completion_ids"] == [[10, 30, 31, 11, 20, 21, 13]] * 2
    assert out["env_mask"] == [[1, 0, 0, 1, 0, 0, 1]] * 2
    assert Env.gate.active == 0

    # Reasoning-only / empty plain text ends the rollout without calling say().
    svc2 = _SpeechService()
    Env2 = environment_factory(ENV, transport=svc2, keepalive_seconds=None, **KEYS)

    class _EmptySpeechTrainer(_FakeTrainer):
        def _generate_single_turn(self, prompt_ids, _images, _mm, num_generations=1):
            self.turn += 1
            return [[12] for _ in prompt_ids], [[-0.1] for _ in prompt_ids], None

        def _parse_response(self, _tokenizer, ids, **_kwargs):
            return {
                "role": "assistant",
                "content": "<think>reasoning only</think>",
                "tool_calls": [],
            }

    trainer2 = _EmptySpeechTrainer()
    out2 = make_rollout_func(Env2)(
        [r["prompt"] for r in _FakeTrainer._alk_batch_inputs], trainer2
    )
    assert trainer2.turn == 1
    assert svc2.say_messages == []
    assert out2["rewards"] == [1.0, 1.0]
    assert Env2.gate.active == 0


def test_trl_default_max_tool_calling_iterations_is_40_and_warns_on_length_clip() -> (
    None
):
    from fi.alk.trainer_adapters.trl import (
        DEFAULT_MAX_TOOL_CALLING_ITERATIONS,
        make_rollout_func,
    )

    assert DEFAULT_MAX_TOOL_CALLING_ITERATIONS == 40

    class _Tok:
        eos_token_id = 99
        pad_token_id = 0

        def apply_chat_template(self, conversation, **_kw):
            return {"input_ids": [1, 2]}

    class _LongLoopService(Service):
        def __init__(self) -> None:
            super().__init__(reward=1.0)
            self.tool_calls = 0

        def stream(self, method, url, *, headers, json_body=None):
            if json_body and json_body.get("name") == "refund":
                self.tool_calls += 1
            yield from super().stream(method, url, headers=headers, json_body=json_body)

    class _LoopTrainer:
        processing_class = _Tok()
        _tokenizer = processing_class
        chat_template = None
        chat_template_kwargs: dict[str, Any] = {}
        max_completion_length = 200
        # Simulate real TRL GRPOTrainer: trainer.max_tool_calling_iterations=sys.maxsize, args=None
        max_tool_calling_iterations = sys.maxsize
        args = SimpleNamespace(max_tool_calling_iterations=None)
        _alk_batch_inputs = [
            {"prompt": [{"role": "user", "content": ""}], "task": "h0"}
        ]

        def __init__(self, target_turns: int) -> None:
            self.turns = 0
            self.target_turns = target_turns

        def _generate_single_turn(self, prompt_ids, _images, _mm, num_generations=1):
            self.turns += 1
            return [[10] for _ in prompt_ids], [[-0.1] for _ in prompt_ids], None

        def _parse_response(self, _tok, _ids, **_kw):
            if self.turns <= self.target_turns:
                return {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "type": "function",
                            "function": {
                                "name": "refund",
                                "arguments": {"order_id": "1"},
                            },
                        }
                    ],
                }
            return {"role": "assistant", "content": "", "tool_calls": []}

        def _get_tool_suffix_ids(self, _msgs):
            return [20]

    # Unset args.max_tool_calling_iterations caps at 40 even though trainer.max_tool_calling_iterations is sys.maxsize.
    svc = _LongLoopService()
    Env = environment_factory(ENV, transport=svc, keepalive_seconds=None, **KEYS)
    trainer = _LoopTrainer(target_turns=50)
    with pytest.warns(UserWarning, match="1 of 1 episodes were cut off by max_tool_calling_iterations=40"):
        out = make_rollout_func(Env)([_LoopTrainer._alk_batch_inputs[0]["prompt"]], trainer)
    assert svc.tool_calls == 40
    assert out["rewards"] == [1.0]
    # The tool-turn cap cut it off, and the batch says so.
    assert out["alk_truncated"] == ["max_tool_calling_iterations"]

    # Explicit args.max_tool_calling_iterations=2 caps at 2.
    svc2 = _LongLoopService()
    Env2 = environment_factory(ENV, transport=svc2, keepalive_seconds=None, **KEYS)
    trainer2 = _LoopTrainer(target_turns=10)
    trainer2.args = SimpleNamespace(max_tool_calling_iterations=2)
    make_rollout_func(Env2)([_LoopTrainer._alk_batch_inputs[0]["prompt"]], trainer2)
    assert svc2.tool_calls == 2

    # When max_completion_length clips an episode, a warning is emitted.
    svc_clip = _LongLoopService()
    Env_clip = environment_factory(
        ENV, transport=svc_clip, keepalive_seconds=None, **KEYS
    )
    trainer_clip = _LoopTrainer(target_turns=10)
    trainer_clip.max_completion_length = 4
    with pytest.warns(UserWarning) as caught:
        out_clip = make_rollout_func(Env_clip)(
            [_LoopTrainer._alk_batch_inputs[0]["prompt"]], trainer_clip
        )
    # The warning counts the cut-off episodes and the batch says what cut each row off.
    said = [str(w.message) for w in caught if "max_completion_length=4" in str(w.message)]
    assert len(said) == 1
    assert "1 of 1 episodes were cut off by max_completion_length=4" in said[0]
    assert out_clip["alk_truncated"] == ["max_completion_length"]

    # An episode that ends inside its budget and its tool turns is not marked, and nothing warns.
    svc_ok = _LongLoopService()
    Env_ok = environment_factory(ENV, transport=svc_ok, keepalive_seconds=None, **KEYS)
    trainer_ok = _LoopTrainer(target_turns=2)
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        out_ok = make_rollout_func(Env_ok)([_LoopTrainer._alk_batch_inputs[0]["prompt"]], trainer_ok)
    assert out_ok["alk_truncated"] == [None]


def test_trl_cut_off_warnings_are_said_once_per_run() -> None:
    """A run whose every step is cut off says so once for each kind of cut-off, not once a step; every batch still
    marks its rows."""
    from fi.alk.trainer_adapters.trl import make_rollout_func

    class _Tok:
        eos_token_id = 99
        pad_token_id = 0

        def apply_chat_template(self, conversation, **_kw):
            return {"input_ids": [1, 2]}

    class _Trainer:
        """Calls a tool on every turn, so each step ends on whichever limit is tighter."""

        processing_class = _Tok()
        _tokenizer = processing_class
        chat_template = None
        chat_template_kwargs: dict[str, Any] = {}
        _alk_batch_inputs = [{"task": "h0"}]

        def __init__(self, *, max_completion_length: int, turns: int) -> None:
            self.max_completion_length = max_completion_length
            self.args = SimpleNamespace(max_tool_calling_iterations=turns)

        def _generate_single_turn(self, prompt_ids, _images, _mm, num_generations=1):
            return [[10] for _ in prompt_ids], [[-0.1] for _ in prompt_ids], None

        def _parse_response(self, _tok, _ids, **_kw):
            call = {"type": "function", "function": {"name": "refund", "arguments": {"order_id": "1"}}}
            return {"role": "assistant", "content": "", "tool_calls": [call]}

        def _get_tool_suffix_ids(self, _msgs):
            return [20]

    def steps(trainer: Any, count: int) -> tuple[list[str], list[Any]]:
        """The cut-off warnings and the marks of ``count`` steps of one run, as a script with no filter sees them."""
        Env = environment_factory(ENV, transport=Service(reward=1.0), keepalive_seconds=None, **KEYS)
        rollout = make_rollout_func(Env)
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            marks = [rollout([[{"role": "user", "content": ""}]], trainer)["alk_truncated"][0] for _ in range(count)]
        return [str(w.message) for w in caught if "cut off by" in str(w.message)], marks

    said, marks = steps(_Trainer(max_completion_length=200, turns=2), 2)
    assert marks == ["max_tool_calling_iterations"] * 2
    assert len(said) == 1 and "max_tool_calling_iterations=2" in said[0]

    said, marks = steps(_Trainer(max_completion_length=4, turns=40), 2)
    assert marks == ["max_completion_length"] * 2
    assert len(said) == 1 and "max_completion_length=4" in said[0]

    # One run cut off both ways says each once; a new run says it again.
    trainer = _Trainer(max_completion_length=200, turns=2)
    said, _ = steps(trainer, 1)
    trainer.max_completion_length, trainer.args = 4, SimpleNamespace(max_tool_calling_iterations=40)
    again, _ = steps(trainer, 2)
    assert len(said) == 1 and len(again) == 1 and "max_completion_length=4" in again[0]
    assert len(steps(_Trainer(max_completion_length=200, turns=2), 1)[0]) == 1


def test_trl_weight_sync_callback_proves_update_and_catches_stale_vllm(
    monkeypatch,
) -> None:
    from fi.alk.trainer_adapters.trl import (
        DEFAULT_WEIGHT_SYNC_PROMPT,
        WeightSyncCallback,
    )

    assert "transfer" not in DEFAULT_WEIGHT_SYNC_PROMPT.lower()

    responses: list[dict[str, Any]] = [
        {"choices": [{"text": "base reply"}]},
        {"choices": [{"logprobs": {"token_logprobs": [-1.0, -2.0]}}]},
        {"choices": [{"logprobs": {"token_logprobs": [-1.0, -2.0001]}}]},
        {"choices": [{"text": "updated reply"}]},
        {"choices": [{"logprobs": {"token_logprobs": [-0.8, -1.5]}}]},
        {"choices": [{"text": "updated reply"}]},
        {"choices": [{"logprobs": {"token_logprobs": [-0.8, -1.5]}}]},
        {"choices": [{"text": "updated reply"}]},
        {"choices": [{"logprobs": {"token_logprobs": [-0.8, -1.5]}}]},
    ]

    class _FakeResp:
        def __init__(self, data: dict[str, Any]) -> None:
            self._data = data

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, Any]:
            return self._data

    def fake_post(_url: str, **_kw: Any) -> _FakeResp:
        return _FakeResp(responses.pop(0))

    cb = WeightSyncCallback(
        "http://127.0.0.1:8009",
        "Qwen/Qwen2.5-3B-Instruct",
        max_unchanged_steps=2,
        http_post=fake_post,
    )
    control = SimpleNamespace(should_training_stop=False)
    cb.on_train_begin(None, SimpleNamespace(global_step=0), control)
    cb.on_log(None, SimpleNamespace(global_step=1), control, logs={"grad_norm": 0.4})
    cb.on_log(
        None,
        SimpleNamespace(global_step=2),
        control,
        logs={"reward": 0.5, "grad_norm": 0.3},
    )
    assert cb.verified_updates == 1
    assert cb.unchanged_streak == 0

    cb.on_log(
        None,
        SimpleNamespace(global_step=3),
        control,
        logs={"reward": 0.5, "grad_norm": 0.2},
    )
    assert cb.unchanged_streak == 1
    with pytest.raises(RuntimeError, match="weight sync failed"):
        cb.on_log(None, SimpleNamespace(global_step=4), control, logs={"reward": 0.5})

    class _FakeBase:
        def __init__(self, **kw: Any) -> None:
            self.kwargs = kw

    _install(monkeypatch, "trl", GRPOTrainer=_FakeBase)
    from fi.alk.trainer_adapters.trl import GRPOTrainer

    with pytest.warns(UserWarning, match="vllm_gpu_memory_utilization"):
        GRPOTrainer(
            model="m",
            args=SimpleNamespace(use_vllm=True, vllm_gpu_memory_utilization=0.9),
        )


def test_trl_zero_std_stop_callback_is_opt_in_and_respects_warmup(monkeypatch) -> None:
    from fi.alk.trainer_adapters.trl import ZeroStdStopCallback

    events: list[dict[str, Any]] = []
    cb = ZeroStdStopCallback(
        consecutive_rounds=3, threshold=0.9, warmup_steps=2, on_stop=events.append
    )
    control = SimpleNamespace(should_training_stop=False)

    # Step 1 is inside warmup_steps=2, so ignored.
    cb.on_log(
        None,
        SimpleNamespace(global_step=1),
        control,
        logs={"frac_reward_zero_std": 1.0},
    )
    assert cb.streak == 0

    cb.on_log(
        None,
        SimpleNamespace(global_step=2),
        control,
        logs={"frac_reward_zero_std": 1.0},
    )
    cb.on_log(
        None,
        SimpleNamespace(global_step=3),
        control,
        logs={"frac_reward_zero_std": 0.95},
    )
    assert cb.streak == 2
    assert control.should_training_stop is False

    cb.on_log(
        None,
        SimpleNamespace(global_step=4),
        control,
        logs={"frac_reward_zero_std": 0.5},
    )
    assert cb.streak == 0

    cb.on_log(
        None,
        SimpleNamespace(global_step=5),
        control,
        logs={"frac_reward_zero_std": 0.9},
    )
    cb.on_log(
        None,
        SimpleNamespace(global_step=6),
        control,
        logs={"frac_reward_zero_std": 1.0},
    )
    assert control.should_training_stop is False
    cb.on_log(
        None,
        SimpleNamespace(global_step=7),
        control,
        logs={"frac_reward_zero_std": 1.0},
    )
    assert control.should_training_stop is True
    assert cb.stopped_at_step == 7
    assert len(events) == 1

    # Opt-in: GRPOTrainer does NOT attach ZeroStdStopCallback by default.
    class _FakeBaseWithCallbacks:
        def __init__(self, *, callbacks=None, **_kw: Any) -> None:
            self.callbacks = list(callbacks or [])

    _install(monkeypatch, "trl", GRPOTrainer=_FakeBaseWithCallbacks)
    from fi.alk.trainer_adapters.trl import GRPOTrainer

    trainer_default = GRPOTrainer(model="m")
    assert not any(
        isinstance(c, ZeroStdStopCallback) for c in trainer_default.callbacks
    )

    trainer_opt_in = GRPOTrainer(model="m", zero_std_stop_rounds=3)
    assert any(isinstance(c, ZeroStdStopCallback) for c in trainer_opt_in.callbacks)


def test_trainer_eval_server_session_keeps_server_alive_until_eval_done() -> None:
    from fi.alk.trainer import EvalServerSession, wait_for_evaluation

    events: list[str] = []
    polls = iter(
        [
            {"evaluation_id": "ev-1", "state": "pending"},
            {"evaluation_id": "ev-1", "state": "running"},
            {
                "evaluation_id": "ev-1",
                "state": "completed",
                "pass_rate": 0.08,
                "ungraded_by": {},
            },
        ]
    )

    class _EvalTransport:
        def request(self, _method, _url, *, headers, json_body=None):
            assert headers
            payload = next(polls)
            events.append(f"poll:{payload['state']}")
            return 200, payload

    def stop_server() -> None:
        events.append("stop_server")

    with EvalServerSession(stop_server) as session:
        session.register(
            lambda: wait_for_evaluation(
                "ev-1",
                poll_interval=0.0,
                transport=_EvalTransport(),
                sleep_fn=lambda _s: None,
                **KEYS,
            )
        )
        assert "stop_server" not in events

    assert events == ["poll:pending", "poll:running", "poll:completed", "stop_server"]
    assert session.results[0]["pass_rate"] == 0.08


def test_trl_run_nograd_parity_check_matches_baseline_and_rejects_ungraded() -> None:
    import threading

    from fi.alk.trainer_adapters.trl import run_nograd_parity_check

    class _Tok:
        eos_token_id = 99
        pad_token_id = 0

        def apply_chat_template(self, conversation, **_kw):
            return {"input_ids": [1, 2]}

    class _ParityTrainer:
        processing_class = _Tok()
        _tokenizer = processing_class
        chat_template = None
        chat_template_kwargs: dict[str, Any] = {}
        max_completion_length = 64

        def _generate_single_turn(self, prompt_ids, _images, _mm, num_generations=1):
            return (
                [[10, 99] for _ in prompt_ids],
                [[-0.1, -0.2] for _ in prompt_ids],
                None,
            )

        def _parse_response(self, _tok, _ids, **_kw):
            return {"role": "assistant", "content": "", "tool_calls": []}

    class _ParityService(Service):
        def __init__(
            self, *, all_ungraded: bool = False, all_zero: bool = False
        ) -> None:
            super().__init__(reward=0.0)
            self._finish_idx = 0
            self._lock = threading.Lock()
            self._all_ungraded = all_ungraded
            self._all_zero = all_zero

        def stream(self, method, url, *, headers, json_body=None):
            if json_body and json_body.get("name") == TERMINAL:
                with self._lock:
                    self._finish_idx += 1
                    if self._all_ungraded:
                        yield "end", json.dumps(ok({"ended": True}, finished=True))
                        return
                    self.reward = (
                        0.0
                        if self._all_zero
                        else (1.0 if self._finish_idx in (1, 15, 29) else 0.0)
                    )
                    yield from super().stream(
                        method, url, headers=headers, json_body=json_body
                    )
                return
            yield from super().stream(method, url, headers=headers, json_body=json_body)

    svc = _ParityService()
    Env = environment_factory(
        ENV,
        max_concurrent_sessions=6,
        transport=svc,
        keepalive_seconds=None,
        **KEYS,
    )
    dataset = [
        {"prompt": [{"role": "user", "content": ""}], "task": f"t-{i}"}
        for i in range(35)
    ]
    report = run_nograd_parity_check(
        Env,
        _ParityTrainer(),
        dataset,
        num_tasks=30,
        baseline_pass_rate=0.079,
        max_rate_diff=0.05,
    )
    assert report["num_tasks"] == 30
    assert report["graded"] == 30
    assert report["passed"] == 3
    assert report["pass_rate"] == pytest.approx(0.1)
    assert report["parity_ok"] is True
    assert report["completion_length_ok"] is True
    assert Env.gate.active == 0

    # All-ungraded must NOT pass parity_ok against a baseline.
    svc_ungraded = _ParityService(all_ungraded=True)
    Env_ungraded = environment_factory(
        ENV,
        max_concurrent_sessions=6,
        transport=svc_ungraded,
        keepalive_seconds=None,
        **KEYS,
    )
    ungraded_report = run_nograd_parity_check(
        Env_ungraded, _ParityTrainer(), dataset, num_tasks=10, baseline_pass_rate=0.079
    )
    assert ungraded_report["graded"] == 0
    assert ungraded_report["parity_ok"] is False

    # 0% pass rate fails default relative tolerance against 7.9% baseline.
    svc_zero = _ParityService(all_zero=True)
    Env_zero = environment_factory(
        ENV,
        max_concurrent_sessions=6,
        transport=svc_zero,
        keepalive_seconds=None,
        **KEYS,
    )
    zero_report = run_nograd_parity_check(
        Env_zero, _ParityTrainer(), dataset, num_tasks=10, baseline_pass_rate=0.079
    )
    assert zero_report["graded"] == 10
    assert zero_report["parity_ok"] is False


def test_trl_rollout_func_drops_failed_generation_per_task_and_grades_rest() -> None:
    from fi.alk.trainer_adapters.trl import make_rollout_func

    class _Tok:
        eos_token_id = 99
        pad_token_id = 0

        def apply_chat_template(self, conversation, **_kw):
            text = "|".join(str(m.get("content", "")) for m in conversation)
            if "bad_turn2" in text:
                return {"input_ids": [1, 101]}
            if "transient_turn1" in text:
                return {"input_ids": [1, 102]}
            return {"input_ids": [1, 103]}

    class _FlakyGenTrainer:
        processing_class = _Tok()
        _tokenizer = processing_class
        chat_template = None
        chat_template_kwargs: dict[str, Any] = {}
        max_completion_length = 64
        max_tool_calling_iterations = 3
        _alk_batch_inputs = [
            {"prompt": [{"role": "user", "content": "bad_turn2"}], "task": "h1"},
            {"prompt": [{"role": "user", "content": "transient_turn1"}], "task": "h2"},
            {"prompt": [{"role": "user", "content": "healthy"}], "task": "h3"},
        ]

        def __init__(self) -> None:
            self._h2_attempts = 0
            self._turn_by_sig: dict[int, dict[str, Any]] = {}

        def _generate_single_turn(self, prompt_ids, _images, _mm, num_generations=1):
            if len(prompt_ids) > 1:
                raise RuntimeError(
                    "500 Internal Server Error: Failed to parse tool call arguments as JSON"
                )
            seq = prompt_ids[0]
            if 501 in seq:
                raise RuntimeError(
                    "500 Internal Server Error: Failed to parse tool call arguments as JSON"
                )
            sig = seq[1] if len(seq) > 1 else 0
            if sig == 102:
                self._h2_attempts += 1
                if self._h2_attempts == 1:
                    raise RuntimeError("500 Internal Server Error: transient")
            if sig == 101:
                tid = 201
                self._turn_by_sig[tid] = {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "type": "function",
                            "function": {"name": "say", "arguments": {"message": "hi"}},
                        }
                    ],
                }
                return [[tid]], [[-0.1]], None
            tid = 202
            self._turn_by_sig[tid] = {
                "role": "assistant",
                "content": "",
                "tool_calls": [],
            }
            return [[tid, 99]], [[-0.1, -0.2]], None

        def _parse_response(self, _tok, ids, **_kw):
            return self._turn_by_sig.get(
                ids[0], {"role": "assistant", "content": "", "tool_calls": []}
            )

        def _get_tool_suffix_ids(self, msgs):
            if any(m.get("name") == "say" for m in msgs):
                return [501]
            return [500]

    svc = Service(reward=1.0)
    tools = [
        {
            "name": "say",
            "description": "Speak to user",
            "input_schema": {
                "type": "object",
                "properties": {"message": {"type": "string"}},
                "required": ["message"],
            },
        },
        {"name": TERMINAL, "description": "End", "input_schema": {"type": "object"}},
    ]
    Env = environment_factory(
        ENV, tools=tools, transport=svc, keepalive_seconds=None, **KEYS
    )
    rollout = make_rollout_func(Env)
    trainer = _FlakyGenTrainer()
    with pytest.warns(UserWarning, match="rollout 0 dropped on generation error"):
        out = rollout([r["prompt"] for r in trainer._alk_batch_inputs], trainer)
    assert out["rewards"] == [None, 1.0, 1.0]
    assert Env.gate.active == 0


def test_trl_rollout_func_terminal_method_and_non_identifier_tool_name_end_to_end() -> (
    None
):
    from fi.alk.trainer_adapters.trl import make_rollout_func

    class _Tok:
        eos_token_id = 99
        pad_token_id = 0

        def apply_chat_template(self, conversation, **_kw):
            return {"input_ids": [1, len(conversation)]}

    class _ToolTrainer:
        processing_class = _Tok()
        _tokenizer = processing_class
        chat_template = None
        chat_template_kwargs: dict[str, Any] = {}
        max_completion_length = 64
        max_tool_calling_iterations = 4
        _alk_batch_inputs = [
            {"prompt": [{"role": "user", "content": ""}], "task": "t1"},
            {"prompt": [{"role": "user", "content": ""}], "task": "t2"},
        ]

        def __init__(self, use_terminal_tool: bool) -> None:
            self._use_terminal_tool = use_terminal_tool
            self._step = 0

        def _generate_single_turn(self, prompt_ids, _images, _mm, num_generations=1):
            self._step += 1
            return (
                [[self._step, 99] for _ in prompt_ids],
                [[-0.1, -0.2] for _ in prompt_ids],
                None,
            )

        def _parse_response(self, _tok, ids, **_kw):
            if ids[0] == 1:
                return {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "type": "function",
                            "function": {"name": "a_b", "arguments": {"x": "ok"}},
                        }
                    ],
                }
            if ids[0] == 2 and self._use_terminal_tool:
                return {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "type": "function",
                            "function": {"name": TERMINAL, "arguments": {}},
                        }
                    ],
                }
            return {"role": "assistant", "content": "", "tool_calls": []}

    seen_calls: list[str] = []

    class _NonIdentSvc(Service):
        def stream(self, method, url, *, headers, json_body=None):
            if url.endswith("/call") and json_body:
                seen_calls.append(str(json_body.get("name")))
            yield from super().stream(method, url, headers=headers, json_body=json_body)

    svc = _NonIdentSvc()
    tools = [
        {
            "name": "a-b",
            "description": "Hyphen tool",
            "input_schema": {
                "type": "object",
                "properties": {"x": {"type": "string"}},
                "required": ["x"],
            },
        },
        {"name": TERMINAL, "description": "End", "input_schema": {"type": "object"}},
    ]
    Env = environment_factory(
        ENV, tools=tools, transport=svc, keepalive_seconds=None, **KEYS
    )
    assert hasattr(Env, "a_b")
    assert hasattr(Env, TERMINAL)
    rollout = make_rollout_func(Env)

    out_terminal = rollout(
        [r["prompt"] for r in _ToolTrainer._alk_batch_inputs],
        _ToolTrainer(use_terminal_tool=True),
    )
    out_plain = rollout(
        [r["prompt"] for r in _ToolTrainer._alk_batch_inputs],
        _ToolTrainer(use_terminal_tool=False),
    )
    assert out_terminal["rewards"] == [1.0, 1.0]
    assert out_plain["rewards"] == [1.0, 1.0]
    assert "a-b" in seen_calls
    assert TERMINAL in seen_calls
    assert Env.gate.active == 0


def test_trl_rollout_func_raises_when_entire_batch_generation_fails() -> None:
    from fi.alk.trainer_adapters.trl import make_rollout_func

    class _Tok:
        eos_token_id = 99
        pad_token_id = 0

        def apply_chat_template(self, conversation, **_kw):
            return {"input_ids": [1, 2]}

    class _DownTrainer:
        processing_class = _Tok()
        _tokenizer = processing_class
        chat_template = None
        chat_template_kwargs: dict[str, Any] = {}
        max_completion_length = 64
        _alk_batch_inputs = [
            {"prompt": [{"role": "user", "content": ""}], "task": "t1"},
            {"prompt": [{"role": "user", "content": ""}], "task": "t2"},
        ]

        def _generate_single_turn(self, prompt_ids, _images, _mm, num_generations=1):
            raise ConnectionError("vLLM server unreachable")

    svc = Service(reward=1.0)
    Env = environment_factory(
        ENV, tools=[], transport=svc, keepalive_seconds=None, **KEYS
    )
    rollout = make_rollout_func(Env)
    with pytest.raises(ConnectionError, match="vLLM server unreachable"):
        rollout([r["prompt"] for r in _DownTrainer._alk_batch_inputs], _DownTrainer())
    assert Env.gate.active == 0


def test_trl_environment_factory_probe_raises_harness_too_old_without_speech_tool() -> (
    None
):
    svc = Service(reward=1.0)
    orig_req = svc.request

    def no_speech_key(method, url, **kwargs):
        status, body = orig_req(method, url, **kwargs)
        if "/task_tools" in url and isinstance(body, dict):
            body = dict(body)
            body.pop("speech_tool", None)
        return status, body

    svc.request = no_speech_key  # type: ignore[method-assign]
    with pytest.raises(TrainerError, match="harness too old"):
        environment_factory(ENV, transport=svc, keepalive_seconds=None, **KEYS)


def test_trl_rollout_func_emits_eval_system_prompt_when_missing() -> None:
    from fi.alk.trainer_adapters.trl import make_rollout_func

    seen_conversations: list[list[dict[str, Any]]] = []

    class _Tok:
        eos_token_id = 99
        pad_token_id = 0

        def apply_chat_template(self, conversation, **_kw):
            seen_conversations.append(list(conversation))
            return {"input_ids": [1, len(conversation)]}

    class _Trainer:
        _alk_batch_inputs = [{}]
        processing_class = _Tok()
        _tokenizer = processing_class
        chat_template = None
        chat_template_kwargs: dict[str, Any] = {}
        max_completion_length = 64

        def _generate_single_turn(self, prompt_ids, _images, _mm, num_generations=1):
            return [[10, 99] for _ in prompt_ids], None, None

        def _parse_response(self, _tok, _ids, **_kw):
            return {"role": "assistant", "content": "", "tool_calls": []}

    class _SpeechSvc(Service):
        def request(self, method, url, *, headers, json_body=None):
            status, body = super().request(
                method, url, headers=headers, json_body=json_body
            )
            if (
                "/task_tools" in url
                and isinstance(body, dict)
                and "?format=openai" in url
            ):
                body["speech_tool"] = {"name": "say"}
            return status, body

    svc = _SpeechSvc(reward=1.0)
    Env = environment_factory(ENV, transport=svc, keepalive_seconds=None, **KEYS)
    rollout = make_rollout_func(Env)
    rollout([[{"role": "user", "content": ""}]], _Trainer())
    assert seen_conversations[0][0]["role"] == "system"
    assert (
        "Speak to the customer only by calling say."
        in seen_conversations[0][0]["content"]
    )
    assert (
        f"When the conversation is over, call {TERMINAL}."
        in seen_conversations[0][0]["content"]
    )

    # Custom system prompt is preserved without duplication.
    seen_conversations.clear()
    rollout(
        [
            [
                {"role": "system", "content": "Custom sys"},
                {"role": "user", "content": ""},
            ]
        ],
        _Trainer(),
    )
    assert [m["role"] for m in seen_conversations[0]] == ["system", "user"]
    assert seen_conversations[0][0]["content"] == "Custom sys"


def test_trl_real_parse_response_qwen25_tool_call_without_custom_parser() -> None:
    """Blocker 1 regression: real trl.chat_template_utils.parse_response parses Qwen2.5 tool calls with no _parse_response."""
    trl_mod = pytest.importorskip("trl")
    ctu = pytest.importorskip("trl.chat_template_utils")
    from transformers import AutoTokenizer

    import fi.alk.trainer_adapters.trl as alk_trl
    from fi.alk.trainer_adapters.trl import (
        make_rollout_func,
    )

    tok = AutoTokenizer.from_pretrained("Qwen/Qwen2.5-0.5B-Instruct")
    assert not hasattr(trl_mod.GRPOTrainer, "_parse_response")

    # Verify FutureAgiGRPOTrainer configures response schema and prefix-preserving training chat template.
    class _StubBaseGRPO:
        def __init__(
            self, *, processing_class=None, rollout_func=None, reward_funcs=None, **_kw
        ):
            self.processing_class = processing_class
            self._tokenizer = processing_class
            self.rollout_func = rollout_func
            self.reward_funcs = reward_funcs
            self.chat_template = None
            self.chat_template_kwargs = {}
            self.max_completion_length = 256
            self.args = SimpleNamespace(max_tool_calling_iterations=None)

    svc = Service(reward=1.0)
    tools = [
        {
            "name": "refund",
            "description": "Refund an order.",
            "input_schema": {
                "type": "object",
                "properties": {"order_id": {"type": "string"}},
                "required": ["order_id"],
            },
        },
        {"name": TERMINAL, "description": "End.", "input_schema": {}},
    ]
    Env = environment_factory(
        ENV, tools=tools, transport=svc, keepalive_seconds=None, **KEYS
    )

    # Patch BaseGRPOTrainer temporarily inside trl to verify __init__ hooks without needing a GPU model.
    orig_grpo = trl_mod.GRPOTrainer
    trl_mod.GRPOTrainer = _StubBaseGRPO
    try:
        from fi.alk.trainer_adapters.trl import _GRPO_TRAINER_CACHE

        _GRPO_TRAINER_CACHE.pop(_StubBaseGRPO, None)
        wrapped_cls = alk_trl.GRPOTrainer
        assert wrapped_cls is not _StubBaseGRPO
        trainer_inst = wrapped_cls(
            model="unused", processing_class=tok, environment_factory=Env
        )
    finally:
        trl_mod.GRPOTrainer = orig_grpo

    assert (
        getattr(trainer_inst.processing_class, "response_template", None) is not None
        or getattr(trainer_inst.processing_class, "response_schema", None) is not None
    )
    assert (
        trainer_inst.chat_template is not None
        or ctu.is_chat_template_prefix_preserving(tok)
    )

    # Now run make_rollout_func with NO _parse_response on a real Qwen2.5 tool-call token sequence.
    tool_call_text = '<tool_call>\n{"name": "refund", "arguments": {"order_id": "ORD-42"}}\n</tool_call><|im_end|>'
    tool_call_ids = tok(tool_call_text, add_special_tokens=False)["input_ids"]
    done_ids = tok("All done.<|im_end|>", add_special_tokens=False)["input_ids"]

    class _NoCustomParserTrainer:
        processing_class = tok
        _tokenizer = tok
        chat_template = trainer_inst.chat_template
        chat_template_kwargs: dict[str, Any] = {}
        max_completion_length = 256
        args = SimpleNamespace(max_tool_calling_iterations=None)
        _alk_batch_inputs = [
            {"prompt": [{"role": "user", "content": ""}], "task": "h1"}
        ]

        def __init__(self) -> None:
            self.turn = 0

        def _generate_single_turn(self, prompt_ids, _images, _mm, num_generations=1):
            self.turn += 1
            if self.turn == 1:
                return [list(tool_call_ids) for _ in prompt_ids], None, None
            return [list(done_ids) for _ in prompt_ids], None, None

    t = _NoCustomParserTrainer()
    assert not hasattr(t, "_parse_response")
    out = make_rollout_func(Env)([[{"role": "user", "content": ""}]], t)
    assert out["rewards"] == [1.0]
    assert any(
        isinstance(body, dict)
        and body.get("name") == "refund"
        and body.get("input") == {"order_id": "ORD-42"}
        for _, body in svc.calls
    )
    assert Env.gate.active == 0


def test_trl_env_rollout_func_configures_schema_lazily_without_grpo_init() -> None:
    """B2 regression: Env.rollout_func / trainer_kwargs() configures response schema lazily on first use."""
    pytest.importorskip("trl")
    ctu = pytest.importorskip("trl.chat_template_utils")
    from transformers import AutoTokenizer

    tok = AutoTokenizer.from_pretrained("Qwen/Qwen2.5-0.5B-Instruct")
    assert getattr(tok, "response_template", None) is None
    assert getattr(tok, "response_schema", None) is None

    svc = Service(reward=1.0)
    tools = [
        {
            "name": "refund",
            "description": "Refund an order.",
            "input_schema": {
                "type": "object",
                "properties": {"order_id": {"type": "string"}},
                "required": ["order_id"],
            },
        },
        {"name": TERMINAL, "description": "End.", "input_schema": {}},
    ]
    Env = environment_factory(
        ENV, tools=tools, transport=svc, keepalive_seconds=None, **KEYS
    )

    tool_call_text = '<tool_call>\n{"name": "refund", "arguments": {"order_id": "ORD-42"}}\n</tool_call><|im_end|>'
    tool_call_ids = tok(tool_call_text, add_special_tokens=False)["input_ids"]
    done_ids = tok("All done.<|im_end|>", add_special_tokens=False)["input_ids"]

    class _RawTrlLikeTrainer:
        def __init__(self) -> None:
            self.processing_class = tok
            self._tokenizer = tok
            self.chat_template = None
            self.chat_template_kwargs: dict[str, Any] = {}
            self.max_completion_length = 256
            self.args = SimpleNamespace(max_tool_calling_iterations=None)
            self._alk_batch_inputs = [
                {"prompt": [{"role": "user", "content": ""}], "task": "h1"}
            ]
            self.turn = 0

        def _generate_single_turn(self, prompt_ids, _images, _mm, num_generations=1):
            self.turn += 1
            if self.turn == 1:
                return [list(tool_call_ids) for _ in prompt_ids], None, None
            return [list(done_ids) for _ in prompt_ids], None, None

    t = _RawTrlLikeTrainer()
    out = Env.rollout_func([[{"role": "user", "content": ""}]], t)
    assert out["rewards"] == [1.0]
    assert (
        getattr(t.processing_class, "response_template", None) is not None
        or getattr(t.processing_class, "response_schema", None) is not None
    )
    assert t.chat_template is not None or ctu.is_chat_template_prefix_preserving(
        t.processing_class
    )
    assert any(
        isinstance(body, dict)
        and body.get("name") == "refund"
        and body.get("input") == {"order_id": "ORD-42"}
        for _, body in svc.calls
    )
    assert Env.gate.active == 0


def test_trl_ensure_tool_chat_template_raises_loudly_when_trl_missing(
    monkeypatch,
) -> None:
    """Missing trl.chat_template_utils raises ImportError instead of silently skipping."""
    from fi.alk.trainer_adapters.trl import _ensure_tool_chat_template

    svc = Service(reward=1.0)
    Env = environment_factory(ENV, transport=svc, keepalive_seconds=None, **KEYS)

    class _TokWithTemplate:
        chat_template = "{{ messages }}"

    class _TrainerWithoutCustomParser:
        processing_class = _TokWithTemplate()
        _tokenizer = processing_class
        chat_template = None

    monkeypatch.setitem(sys.modules, "trl", None)
    monkeypatch.setitem(sys.modules, "trl.chat_template_utils", None)
    with pytest.raises(ImportError, match="trl.chat_template_utils"):
        _ensure_tool_chat_template(_TrainerWithoutCustomParser(), Env)


def test_trl_run_nograd_parity_check_rejects_too_few_graded_even_when_rate_matches() -> (
    None
):
    """SF6 guard: parity_ok is False when graded < required_graded even if pass_rate == baseline."""
    import threading

    from fi.alk.trainer_adapters.trl import run_nograd_parity_check

    class _Tok:
        eos_token_id = 99
        pad_token_id = 0

        def apply_chat_template(self, conversation, **_kw):
            return {"input_ids": [1, 2]}

    class _ParityTrainer:
        processing_class = _Tok()
        _tokenizer = processing_class
        chat_template = None
        chat_template_kwargs: dict[str, Any] = {}
        max_completion_length = 64

        def _generate_single_turn(self, prompt_ids, _images, _mm, num_generations=1):
            return [[10, 99] for _ in prompt_ids], None, None

        def _parse_response(self, _tok, _ids, **_kw):
            return {"role": "assistant", "content": "", "tool_calls": []}

    class _SparseGradedService(Service):
        def __init__(self) -> None:
            super().__init__(reward=0.0)
            self._finish_idx = 0
            self._lock = threading.Lock()

        def stream(self, method, url, *, headers, json_body=None):
            if json_body and json_body.get("name") == TERMINAL:
                with self._lock:
                    self._finish_idx += 1
                    idx = self._finish_idx
                    if idx > 2:
                        yield "end", json.dumps(ok({"ended": True}, finished=True))
                        return
                    self.reward = 1.0 if idx == 1 else 0.0
                    yield from super().stream(
                        method, url, headers=headers, json_body=json_body
                    )
                return
            yield from super().stream(method, url, headers=headers, json_body=json_body)

    svc = _SparseGradedService()
    Env = environment_factory(
        ENV,
        max_concurrent_sessions=6,
        transport=svc,
        keepalive_seconds=None,
        **KEYS,
    )
    dataset = [
        {"prompt": [{"role": "user", "content": ""}], "task": f"t-{i}"}
        for i in range(10)
    ]
    report = run_nograd_parity_check(
        Env,
        _ParityTrainer(),
        dataset,
        num_tasks=10,
        baseline_pass_rate=0.5,
    )
    assert report["graded"] == 2
    assert report["pass_rate"] == pytest.approx(0.5)
    assert report["rate_diff"] == pytest.approx(0.0)
    assert report["parity_ok"] is False


def test_trl_default_system_prompt_leads_with_the_environments_agent_brief(caplog: pytest.LogCaptureFixture) -> None:
    """The listing's `agent_brief` (the agent's role, the world's clock, its policy) opens the default system prompt;
    an environment that serves none keeps the generic line. A model given only the generic line cannot know the
    world's date."""
    from fi.alk.trainer_adapters.trl import _default_system_prompt, _tool_use_prompt, _with_default_system_prompt

    brief = "You are the clinic front desk. It is Monday 26 October 2026. Verify the patient first."

    class _BriefSvc(Service):
        def request(self, method, url, *, headers, json_body=None):
            status, body = super().request(method, url, headers=headers, json_body=json_body)
            if "/task_tools" in url and "?format=openai" in url and isinstance(body, dict):
                body["agent_brief"] = brief
            return status, body

    served = environment_factory(ENV, transport=_BriefSvc(), keepalive_seconds=None, **KEYS)
    prompt = _default_system_prompt(served)
    assert prompt == brief + "\n\n" + _tool_use_prompt(served)
    rows = _with_default_system_prompt([{"role": "user", "content": ""}], served)
    assert rows[0] == {"role": "system", "content": prompt}
    # A system prompt the caller wrote is never replaced.
    own = [{"role": "system", "content": "mine"}, {"role": "user", "content": ""}]
    assert _with_default_system_prompt(own, served) == own

    plain = environment_factory(ENV, transport=Service(), keepalive_seconds=None, **KEYS)
    assert _default_system_prompt(plain) == _tool_use_prompt(plain)

    # `tools=` opens no probe episode, so nothing reads the brief: it says so, and takes the brief by name instead.
    tools = [{"name": "say", "description": "Speak.", "input_schema": {}}]
    with warnings.catch_warnings(), caplog.at_level("WARNING", logger="fi.alk.trainer_adapters.trl"):
        warnings.simplefilter("error")  # said in the log: a caller that counts its warnings sees no new one
        blind = environment_factory(ENV, tools=tools, transport=Service(), keepalive_seconds=None, **KEYS)
    assert [record.levelname for record in caplog.records] == ["WARNING"]
    assert _default_system_prompt(blind) == _tool_use_prompt(blind)
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        told = environment_factory(
            ENV, tools=tools, agent_brief=brief, transport=Service(), keepalive_seconds=None, **KEYS
        )
        none = environment_factory(ENV, tools=tools, agent_brief="", transport=Service(), keepalive_seconds=None, **KEYS)
    assert _default_system_prompt(told) == brief + "\n\n" + _tool_use_prompt(told)
    assert _default_system_prompt(none) == _tool_use_prompt(none)


def test_trl_each_episode_gets_the_clock_line_of_its_own_brief() -> None:
    """Two episodes whose worlds stand at different dates are each told their own date, not the probe episode's:
    the prompt is built after reset, from the brief in that episode's own listing."""
    from fi.alk.trainer_adapters.trl import _default_system_prompt, _tool_use_prompt, make_rollout_func

    def brief(sid: str) -> str:
        return f"You are the clinic front desk.\n\nIt is day {sid} in this world."

    class _ClockSvc(Service):
        """Serves each session a brief closed with its own clock, and names the session in its observation."""

        refuse_brief = ""  # the session whose own listing is refused

        def request(self, method, url, *, headers, json_body=None):
            status, body = super().request(method, url, headers=headers, json_body=json_body)
            sid = headers.get("X-Session-ID", "")
            if sid == self.refuse_brief and "/task_tools?format=openai" in url:
                return 410, {"error": "session_expired", "message": "idle"}
            if url.endswith("/prompt"):
                return status, [{"type": "text", "text": f"session {sid}"}]
            if "/task_tools" in url and "?format=openai" in url and isinstance(body, dict):
                body["agent_brief"] = brief(sid)
            return status, body

    def listings(svc: Service) -> int:
        return sum("/task_tools?format=openai" in url for url, _ in svc.calls)

    seen: list[list[dict[str, Any]]] = []

    class _Tok:
        eos_token_id = 99
        pad_token_id = 0

        def apply_chat_template(self, conversation, **_kw):
            seen.append(list(conversation))
            return {"input_ids": [1, 2]}

    class _Trainer:
        _alk_batch_inputs = [{"task_index": 0}, {"task_index": 1}]
        processing_class = _Tok()
        _tokenizer = processing_class
        chat_template = None
        chat_template_kwargs: dict[str, Any] = {}
        max_completion_length = 64

        def _generate_single_turn(self, prompt_ids, _images, _mm, num_generations=1):
            return [[10, 99] for _ in prompt_ids], None, None

        def _parse_response(self, _tok, _ids, **_kw):
            return {"role": "assistant", "content": "", "tool_calls": []}

    def rollout(env_cls: Any) -> list[tuple[str, str]]:
        """Each row's (system prompt, observation) as the model saw them."""
        seen.clear()
        make_rollout_func(env_cls)([[{"role": "user", "content": ""}] for _ in range(2)], _Trainer())
        return [(rows[0]["content"], rows[-1]["content"]) for rows in seen[:2]]

    served = environment_factory(ENV, transport=_ClockSvc(), keepalive_seconds=None, **KEYS)
    how = _tool_use_prompt(served)
    assert _default_system_prompt(served) == brief("sid-1") + "\n\n" + how  # the probe's, until an episode opens
    told = rollout(served)
    assert sorted(observation for _, observation in told) == ["session sid-2", "session sid-3"]
    for system, observation in told:
        assert system == brief(observation.removeprefix("session ")) + "\n\n" + how

    # Opened without the round's prefetch, an episode still reads its own.
    alone = served()
    alone.reset(task_index=0)
    assert _default_system_prompt(alone) == brief("sid-4") + "\n\n" + how
    alone.get_reward()

    # An episode whose own listing cannot be read is dropped like any episode that fails to open; the rest go on.
    lost_svc = _ClockSvc()
    lost = environment_factory(ENV, transport=lost_svc, keepalive_seconds=None, **KEYS)
    lost_svc.refuse_brief = "sid-2"
    seen.clear()
    out = make_rollout_func(lost)([[{"role": "user", "content": ""}] for _ in range(2)], _Trainer())
    assert sorted(out["rewards"], key=str) == [1.0, None]
    kept = [rows[0]["content"] for rows in seen if rows[-1]["content"] == "session sid-3"]
    assert kept == [brief("sid-3") + "\n\n" + how]
    assert lost.gate.active == 0

    # No brief: the prompt is the generic line and no episode asks for the listing that carries one.
    plain_svc = Service()
    plain = environment_factory(ENV, transport=plain_svc, keepalive_seconds=None, **KEYS)
    probed = listings(plain_svc)
    assert [system for system, _ in rollout(plain)] == [_tool_use_prompt(plain)] * 2
    assert listings(plain_svc) == probed

    # A brief the caller passed is used as given for every episode.
    own_svc = _ClockSvc()
    own = environment_factory(ENV, agent_brief="Mine.", transport=own_svc, keepalive_seconds=None, **KEYS)
    probed = listings(own_svc)
    assert [system for system, _ in rollout(own)] == ["Mine.\n\n" + _tool_use_prompt(own)] * 2
    assert listings(own_svc) == probed


def test_trl_default_system_prompt_uses_sanitized_tool_names() -> None:
    """N1 regression: default system prompt names tools as the model sees them (sanitized)."""
    from fi.alk.trainer_adapters.trl import _default_system_prompt

    class _HyphenToolSvc(Service):
        def request(self, method, url, *, headers, json_body=None):
            status, body = super().request(
                method, url, headers=headers, json_body=json_body
            )
            if "/task_tools" in url and isinstance(body, dict):
                body["tools"] = [
                    {
                        "name": "say-text",
                        "description": "Speak.",
                        "input_schema": {
                            "type": "object",
                            "properties": {"message": {"type": "string"}},
                            "required": ["message"],
                        },
                    },
                    {
                        "name": "end-conversation",
                        "description": "End.",
                        "input_schema": {},
                    },
                ]
                body["terminal_tool"] = {"name": "end-conversation"}
                if "?format=openai" in url:
                    body["speech_tool"] = {"name": "say-text"}
            return status, body

    Env = environment_factory(
        ENV, transport=_HyphenToolSvc(), keepalive_seconds=None, **KEYS
    )
    prompt = _default_system_prompt(Env)
    assert "calling say_text." in prompt
    assert "call end_conversation." in prompt
    assert "say-text" not in prompt
    assert "end-conversation" not in prompt


def test_trainer_parse_prompt_joins_text_blocks_with_double_newline() -> None:
    """N2 regression: Episode._parse_prompt joins text blocks with '\\n\\n' like eval."""
    from fi.alk.trainer import Episode

    joined = Episode._parse_prompt(
        [
            {"type": "text", "text": "First block."},
            {"type": "image", "url": "ignored"},
            {"type": "text", "text": "Second block."},
        ]
    )
    assert joined == "First block.\n\nSecond block."


def test_trl_ensure_tool_chat_template_preserves_existing_response_schema(
    monkeypatch,
) -> None:
    """S1 regression: existing response_schema or response_template on tokenizer is kept, never overwritten."""
    from fi.alk.trainer_adapters.trl import _ensure_tool_chat_template

    svc = Service(reward=1.0)
    Env = environment_factory(ENV, transport=svc, keepalive_seconds=None, **KEYS)

    def _forbid_add_schema(_tok):
        raise AssertionError("add_response_schema must not overwrite existing schema")

    _install(
        monkeypatch,
        "trl.chat_template_utils",
        add_response_schema=_forbid_add_schema,
        get_training_chat_template=lambda tok: tok.chat_template,
        is_chat_template_prefix_preserving=lambda _tok: True,
    )

    custom_schema = {"type": "object", "properties": {"custom": {"type": "string"}}}

    class _TokWithSchema:
        chat_template = "{{ messages }}"
        response_schema = custom_schema

    class _TokWithTemplate:
        chat_template = "{{ messages }}"
        response_template = "<|custom_assistant|>"

    for tok in (_TokWithSchema(), _TokWithTemplate()):
        trainer = SimpleNamespace(
            processing_class=tok,
            _tokenizer=tok,
            chat_template=None,
        )
        _ensure_tool_chat_template(trainer, Env)
        assert trainer.processing_class is tok
        assert getattr(trainer.processing_class, "response_schema", None) in (
            custom_schema,
            None,
        )
        assert getattr(trainer.processing_class, "response_template", None) in (
            "<|custom_assistant|>",
            None,
        )


def test_trl_rollout_func_clipped_rollout_does_not_repeat_last_tool_call() -> None:
    """Clipped rollout is removed from active_idxs so its last tool call runs once while others continue."""
    from fi.alk.trainer_adapters.trl import make_rollout_func

    class _Tok:
        eos_token_id = 99
        pad_token_id = 0

        def apply_chat_template(self, conversation, **_kw):
            return {"input_ids": [1, len(conversation)]}

    class _ClipTrainer:
        processing_class = _Tok()
        _tokenizer = processing_class
        chat_template = None
        chat_template_kwargs: dict[str, Any] = {}
        max_completion_length = 4
        args = SimpleNamespace(max_tool_calling_iterations=10)
        _alk_batch_inputs = [
            {"prompt": [{"role": "user", "content": ""}], "task": "t1"},
            {"prompt": [{"role": "user", "content": ""}], "task": "t2"},
        ]

        def __init__(self) -> None:
            self.gen_round = 0

        def _generate_single_turn(self, prompt_ids, _images, _mm, num_generations=1):
            self.gen_round += 1
            if self.gen_round == 1:
                assert len(prompt_ids) == 2
                return [[11], [12]], None, None
            if self.gen_round == 2:
                assert len(prompt_ids) == 1
                return [[22]], None, None
            assert len(prompt_ids) == 1
            return [[32, 99]], None, None

        def _parse_response(self, _tok, ids, **_kw):
            tid = ids[0]
            if tid == 11:
                return {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "type": "function",
                            "function": {
                                "name": "refund",
                                "arguments": {"order_id": "ORD-0"},
                            },
                        }
                    ],
                }
            if tid == 12:
                return {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "type": "function",
                            "function": {
                                "name": "refund",
                                "arguments": {"order_id": "ORD-1"},
                            },
                        }
                    ],
                }
            if tid == 22:
                return {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "type": "function",
                            "function": {
                                "name": "refund",
                                "arguments": {"order_id": "ORD-1-b"},
                            },
                        }
                    ],
                }
            return {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "type": "function",
                        "function": {"name": TERMINAL, "arguments": {}},
                    }
                ],
            }

        def _get_tool_suffix_ids(self, msgs):
            if any("ORD-0" in str(m.get("content", "")) for m in msgs):
                return [501, 502, 503, 504]
            return [500]

    class _EchoRefundService(Service):
        def stream(self, method, url, *, headers, json_body=None):
            if json_body and json_body.get("name") == "refund":
                self.calls.append((url, json_body))
                order_id = json_body.get("input", {}).get("order_id", "")
                yield "end", json.dumps(ok({"order_id": order_id}, finished=False))
                return
            yield from super().stream(method, url, headers=headers, json_body=json_body)

    svc = _EchoRefundService(reward=1.0)
    tools = [
        {
            "name": "refund",
            "description": "Refund an order.",
            "input_schema": {
                "type": "object",
                "properties": {"order_id": {"type": "string"}},
                "required": ["order_id"],
            },
        },
        {"name": TERMINAL, "description": "End.", "input_schema": {}},
    ]
    Env = environment_factory(
        ENV, tools=tools, transport=svc, keepalive_seconds=None, **KEYS
    )
    trainer = _ClipTrainer()
    with pytest.warns(UserWarning, match="max_completion_length=4"):
        out = make_rollout_func(Env)(
            [r["prompt"] for r in trainer._alk_batch_inputs], trainer
        )

    refund_orders = [
        body["input"]["order_id"]
        for _, body in svc.calls
        if isinstance(body, dict) and body.get("name") == "refund"
    ]
    assert refund_orders.count("ORD-0") == 1
    assert "ORD-1" in refund_orders
    assert "ORD-1-b" in refund_orders
    assert out["completion_ids"][0] == [11]
    assert out["rewards"][1] == 1.0
    assert Env.gate.active == 0


def test_trl_rollout_func_truncated_post_seq_stops_rollout() -> None:
    """A rollout whose post_seq is truncated at max_completion_length stops and does not execute another turn."""
    from fi.alk.trainer_adapters.trl import make_rollout_func

    class _Tok:
        eos_token_id = 99
        pad_token_id = 0

        def apply_chat_template(self, conversation, **_kw):
            return {"input_ids": [1, len(conversation)]}

    class _TruncTrainer:
        processing_class = _Tok()
        _tokenizer = processing_class
        chat_template = None
        chat_template_kwargs: dict[str, Any] = {}
        max_completion_length = 4
        args = SimpleNamespace(max_tool_calling_iterations=10)
        _alk_batch_inputs = [
            {"prompt": [{"role": "user", "content": ""}], "task": "t1"},
            {"prompt": [{"role": "user", "content": ""}], "task": "t2"},
        ]

        def __init__(self) -> None:
            self.gen_round = 0

        def _generate_single_turn(self, prompt_ids, _images, _mm, num_generations=1):
            self.gen_round += 1
            if self.gen_round == 1:
                assert len(prompt_ids) == 2
                return [[11], [12]], None, None
            if self.gen_round == 2:
                assert len(prompt_ids) == 2
                return [[21, 22, 23], [24]], None, None
            assert len(prompt_ids) == 1
            return [[32, 99]], None, None

        def _parse_response(self, _tok, ids, **_kw):
            tid = ids[0]
            if tid == 11:
                return {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "type": "function",
                            "function": {
                                "name": "refund",
                                "arguments": {"order_id": "ORD-0"},
                            },
                        }
                    ],
                }
            if tid == 21:
                return {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "type": "function",
                            "function": {
                                "name": "refund",
                                "arguments": {"order_id": "ORD-0-repeat"},
                            },
                        }
                    ],
                }
            if tid in (12, 24):
                order = "ORD-1" if tid == 12 else "ORD-1-b"
                return {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "type": "function",
                            "function": {
                                "name": "refund",
                                "arguments": {"order_id": order},
                            },
                        }
                    ],
                }
            return {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "type": "function",
                        "function": {"name": TERMINAL, "arguments": {}},
                    }
                ],
            }

        def _get_tool_suffix_ids(self, _msgs):
            return [500]

    svc = Service(reward=1.0)
    tools = [
        {
            "name": "refund",
            "description": "Refund an order.",
            "input_schema": {
                "type": "object",
                "properties": {"order_id": {"type": "string"}},
                "required": ["order_id"],
            },
        },
        {"name": TERMINAL, "description": "End.", "input_schema": {}},
    ]
    Env = environment_factory(
        ENV, tools=tools, transport=svc, keepalive_seconds=None, **KEYS
    )
    trainer = _TruncTrainer()
    with pytest.warns(UserWarning, match="max_completion_length=4"):
        out = make_rollout_func(Env)(
            [r["prompt"] for r in trainer._alk_batch_inputs], trainer
        )
    # Both rows ran out of budget on a turn after a tool result.
    assert out["alk_truncated"] == ["max_completion_length", "max_completion_length"]

    # A mixed batch: row 0's second turn runs over the budget, row 1 ends itself inside it. The mark follows the row.
    class _MixedTrainer(_TruncTrainer):
        def _generate_single_turn(self, prompt_ids, _images, _mm, num_generations=1):
            self.gen_round += 1
            if self.gen_round == 1:
                return [[11], [12]], None, None
            return [[21, 22, 23], [31]][: len(prompt_ids)], None, None

    mixed = _MixedTrainer()
    Env_mixed = environment_factory(ENV, tools=tools, transport=Service(reward=1.0), keepalive_seconds=None, **KEYS)
    with pytest.warns(UserWarning, match="1 of 2 episodes were cut off by max_completion_length=4"):
        out_mixed = make_rollout_func(Env_mixed)([r["prompt"] for r in mixed._alk_batch_inputs], mixed)
    assert out_mixed["alk_truncated"] == ["max_completion_length", None]

    # The other clip site: the tool result alone no longer fits, so both rows stop before another turn.
    tight = _TruncTrainer()
    tight.max_completion_length = 1
    Env_tight = environment_factory(ENV, tools=tools, transport=Service(reward=1.0), keepalive_seconds=None, **KEYS)
    with pytest.warns(UserWarning, match="2 of 2 episodes were cut off by max_completion_length=1"):
        out_tight = make_rollout_func(Env_tight)([r["prompt"] for r in tight._alk_batch_inputs], tight)
    assert out_tight["alk_truncated"] == ["max_completion_length", "max_completion_length"]
    assert tight.gen_round == 1

    refund_orders = [
        body["input"]["order_id"]
        for _, body in svc.calls
        if isinstance(body, dict) and body.get("name") == "refund"
    ]
    assert refund_orders.count("ORD-0") == 1
    assert "ORD-0-repeat" not in refund_orders
    assert len(out["completion_ids"][0]) == 4
    assert out["rewards"][1] == 1.0
    assert Env.gate.active == 0


_CHOICE_TOOL = {
    "name": "verify_identity",
    "description": "Verify customer identity.",
    "input_schema": {
        "type": "object",
        "properties": {
            "challenge_type": {
                "type": "string",
                "enum": ["passcode", "kba", "otp"],
                "description": "Verification method.",
            },
            "flags": {
                "type": "array",
                "items": {"type": "string", "enum": ["urgent", "vip"]},
                "description": "Priority flags.",
            },
            "line_items": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "sku": {"type": "string"},
                        "quantities": {"type": "array", "items": {"type": "integer"}},
                    },
                    "required": ["sku"],
                },
                "description": "Order line items.",
            },
        },
        "required": ["challenge_type", "flags"],
    },
}
_PLAIN_TOOL = {
    "name": "refund-order",
    "description": "Refund an order.",
    "input_schema": {
        "type": "object",
        "properties": {
            "note": {"type": "string"},
            "order_id": {
                "type": "string",
                "description": "Order to refund.\nSecond line.",
            },
            "amount": {"type": "integer", "description": "Amount in cents."},
        },
        "required": ["order_id", "amount"],
    },
}
# What dev (614b68a00) renders for _PLAIN_TOOL: transformers.get_json_schema of its typed method.
_PLAIN_TOOL_ON_DEV = {
    "type": "function",
    "function": {
        "name": "refund_order",
        "description": "Refund an order.",
        "parameters": {
            "type": "object",
            "properties": {
                "order_id": {"type": "string", "description": "Order to refund."},
                "amount": {"type": "integer", "description": "Amount in cents."},
                "note": {"type": "string", "description": "note"},
            },
            "required": ["order_id", "amount"],
        },
        "return": {"type": "string"},
    },
}


def _listed(spec: Mapping[str, Any], name: str | None = None) -> dict[str, Any]:
    """The ``/task_tools?format=openai`` entry for an ORS tool spec."""
    return {
        "type": "function",
        "function": {
            "name": name or spec["name"],
            "description": spec["description"],
            "parameters": spec["input_schema"] or {"type": "object", "properties": {}},
        },
    }


class _ListingService(Service):
    """Lists ``ors_tools`` plus the terminal tool, as ORS specs or as openai entries by ``format``."""

    def __init__(self, ors_tools: list[dict[str, Any]], **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.ors_tools = [
            *ors_tools,
            {"name": TERMINAL, "description": "End.", "input_schema": {}},
        ]

    def request(self, method, url, *, headers, json_body=None):
        if "task_tools" in url:
            openai = "format=openai" in url
            return 200, {
                "tools": [_listed(s) for s in self.ors_tools]
                if openai
                else self.ors_tools,
                "terminal_tool": {"name": TERMINAL},
                "speech_tool": None,
            }
        return super().request(method, url, headers=headers, json_body=json_body)


def _listing_env(*ors_tools: dict[str, Any]) -> Any:
    return environment_factory(
        ENV,
        transport=_ListingService(list(ors_tools), reward=1.0),
        keepalive_seconds=None,
        **KEYS,
    )


def test_trl_tool_with_enum_or_items_renders_its_openai_listing() -> None:
    """A tool with enum or items reaches apply_chat_template as its /task_tools?format=openai entry."""
    import typing

    from fi.alk.trainer_adapters.trl import make_rollout_func

    Env = _listing_env(_CHOICE_TOOL)
    expected = [_listed(_CHOICE_TOOL), Env.end_conversation]
    assert Env._tool_schemas() == expected

    # The typed method carries the same choices, for the stock trl.GRPOTrainer path.
    ann = Env.verify_identity.__annotations__
    assert ann["challenge_type"] == typing.Literal["passcode", "kba", "otp"]
    assert ann["flags"] == list[typing.Literal["urgent", "vip"]]
    assert ann["line_items"] == list[dict]

    seen_tools: list[Any] = []

    class _CaptureTok:
        eos_token_id = 2

        def apply_chat_template(self, conversation, tools=None, **_kw):
            if tools:
                seen_tools.append(tools)
            return {"input_ids": [1, len(conversation)]}

    class _Trainer:
        processing_class = _CaptureTok()
        _tokenizer = processing_class
        chat_template = None
        chat_template_kwargs: dict[str, Any] = {}
        max_completion_length = 64
        args = SimpleNamespace(max_tool_calling_iterations=None)
        _alk_batch_inputs = [
            {"prompt": [{"role": "user", "content": ""}], "task": "h1"}
        ]

        def _generate_single_turn(
            self, prompt_ids, _i=None, _m=None, num_generations=1
        ):
            return [[9] for _ in prompt_ids], None, None

        def _parse_response(self, _tok, _ids, *, prefix=None, tools=None):
            del prefix, tools
            return {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "type": "function",
                        "function": {"name": TERMINAL, "arguments": {}},
                    }
                ],
            }

    out = make_rollout_func(Env)([[{"role": "user", "content": ""}]], _Trainer())
    assert out["rewards"] == [1.0]
    assert seen_tools and seen_tools[0] == expected
    assert Env.gate.active == 0


def test_trl_tool_without_enum_or_items_renders_as_on_dev() -> None:
    """A tool with no enum and no items keeps dev's rendering, byte for byte, in the Qwen2.5 prompt."""
    pytest.importorskip("trl")
    from transformers import AutoTokenizer
    from transformers.utils import get_json_schema

    Env = _listing_env(_PLAIN_TOOL, _CHOICE_TOOL)
    assert Env._tool_schemas() == [
        Env.refund_order,
        _listed(_CHOICE_TOOL),
        Env.end_conversation,
    ]
    assert get_json_schema(Env.refund_order) == _PLAIN_TOOL_ON_DEV

    tok = AutoTokenizer.from_pretrained("Qwen/Qwen2.5-0.5B-Instruct")
    convo = [{"role": "user", "content": "Help me."}]
    rendered = tok.apply_chat_template(
        convo, tools=Env._tool_schemas(), tokenize=False, add_generation_prompt=True
    )
    assert json.dumps(_PLAIN_TOOL_ON_DEV) in rendered
    assert json.dumps(_listed(_CHOICE_TOOL)) in rendered
    assert '"enum": ["passcode", "kba", "otp"]' in rendered
    assert '"required": ["challenge_type", "flags"]' in rendered

    # With no enum or items anywhere, the whole prompt is the one dev renders from the typed methods.
    Plain = _listing_env(_PLAIN_TOOL)
    assert Plain._tool_schemas() == Plain._tool_methods()
    assert not Plain._listed_tool_schemas


def test_trl_scalar_and_text_union_types_keep_the_scalar_type() -> None:
    """A number, integer or flag published as "that type or a string" renders as that type, not as text."""
    from fi.alk.trainer_adapters.trl import _schema_to_annotation

    assert _schema_to_annotation({"type": ["number", "string"]}) is float
    assert _schema_to_annotation({"type": ["integer", "string"]}) is int
    assert _schema_to_annotation({"type": ["boolean", "string"]}) is bool
    assert _schema_to_annotation({"type": ["number", "null"]}) is float
    assert _schema_to_annotation({"type": "number"}) is float
    assert _schema_to_annotation({"type": "string"}) is str
    assert _schema_to_annotation({"type": ["string"]}) is str
    assert _schema_to_annotation({"type": ["integer", "number", "string"]}) is str


def test_trl_enum_of_objects_or_arrays_keeps_the_plain_type() -> None:
    """An enum typing.Literal cannot hold falls back to the declared type, so the typed method still renders."""
    pytest.importorskip("transformers")
    from transformers.utils import get_json_schema

    from fi.alk.trainer_adapters.trl import _schema_to_annotation

    assert _schema_to_annotation({"type": "string", "enum": [{"k": 1}]}) is str
    assert _schema_to_annotation({"type": "array", "enum": [[1], [2]]}) is list
    assert _schema_to_annotation({"enum": ["a", ["b"]]}) is str

    Env = environment_factory(
        ENV,
        tools=[
            {
                "name": "pick",
                "description": "Pick one.",
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "choice": {"type": "object", "enum": [{"k": 1}, {"k": 2}]},
                        "pair": {"type": "array", "enum": [[1, 2], [3, 4]]},
                    },
                    "required": ["choice"],
                },
            }
        ],
        transport=Service(),
        keepalive_seconds=None,
        **KEYS,
    )
    assert Env.pick.__annotations__ == {"return": str, "choice": dict, "pair": list}
    params = get_json_schema(Env.pick)["function"]["parameters"]
    assert set(params["properties"]) == {"choice", "pair"}
    assert "enum" not in params["properties"]["choice"]


def test_trl_explicit_tools_and_renamed_tools_keep_enum_and_items() -> None:
    """With ``tools=`` (no listing probe) and with a tool renamed for Python, the schema keeps enum and items."""
    renamed_choice = {**_CHOICE_TOOL, "name": "verify-identity"}

    svc = Service()
    Env = environment_factory(
        ENV,
        tools=[renamed_choice, _PLAIN_TOOL],
        transport=svc,
        keepalive_seconds=None,
        **KEYS,
    )
    assert svc.calls == []
    assert Env._tool_name_map == {
        "verify_identity": "verify-identity",
        "refund_order": "refund-order",
    }
    assert Env._tool_schemas() == [
        _listed(_CHOICE_TOOL, name="verify_identity"),
        Env.refund_order,
    ]

    Probed = _listing_env(renamed_choice, _PLAIN_TOOL)
    assert Probed._tool_schemas() == [
        _listed(_CHOICE_TOOL, name="verify_identity"),
        Probed.refund_order,
        Probed.end_conversation,
    ]


def test_a_dropped_episode_logs_why(caplog: pytest.LogCaptureFixture) -> None:
    from fi.alk.trainer_adapters._core import classify

    error = TrainerError(
        "sandbox busy", code="sandbox_unavailable", status=503, retryable=True
    )
    with caplog.at_level("WARNING", logger="fi.alk.trainer_adapters._core"):
        dropped = classify(error)
    assert dropped == Dropped("sandbox_unavailable")
    assert (
        "episode dropped (sandbox_unavailable): TrainerError: sandbox busy"
        in caplog.text
    )


def test_the_generic_prompt_lines_are_the_ones_the_platform_evaluation_uses() -> None:
    """A checkpoint is evaluated on the platform under the prompt it trained on only while both sides build it
    from the same words. The platform pins the same two strings in its own test; change them together."""
    import fi.alk.trainer_adapters.trl as alk_trl
    from fi.alk import trainer as sdk

    assert alk_trl.DEFAULT_EVAL_SYSTEM_PROMPT == (
        "You are an agent helping a customer. Use the tools to act. {speech_line}"
        "When the conversation is over, call {terminal}."
    )
    assert sdk.CORPUS_SYSTEM_PROMPT == (
        "Follow the instructions in the prompt carefully and provide your final answer directly."
    )

    # Which of the two: the corpus line only for an episode that takes its answer in the terminal call and has
    # nobody to speak to, as the platform decides it.
    def how(terminal_arg: str | None, speech: str | None) -> str:
        env = type("E", (), {"_terminal_arg": terminal_arg, "_speech_tool": speech, "_terminal_tool": "finish"})
        return alk_trl._tool_use_prompt(env)

    customer = alk_trl.DEFAULT_EVAL_SYSTEM_PROMPT.format(
        speech_line="Speak to the customer only by calling say. ", terminal="finish"
    )
    assert how("answer", None) == sdk.CORPUS_SYSTEM_PROMPT
    assert how("answer", "say") == customer
    assert how(None, "say") == customer
    assert how(None, None) == alk_trl.DEFAULT_EVAL_SYSTEM_PROMPT.format(speech_line="", terminal="finish")
