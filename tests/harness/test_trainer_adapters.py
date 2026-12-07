"""The trainer adapters: an ungraded or lost episode never moves the update, what stops a run still stops it, one
session cap per process, and the shaping and token helpers.

TRL, veRL and Tinker are not installed here. TRL's adapter needs none of TRL's code; veRL's and Tinker's base classes
are replaced by stand-ins with the same names and signatures as verl 0.9.0 and tinker-cookbook 0.8.0, so what is
tested is our side of those interfaces.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import sys
import types
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import pytest
import torch
from trainer_fakes import KEYS, TERMINAL, AsyncService, Service

from fi.alk.trainer import EpisodeResult
from fi.alk.trainer_adapters import (
    SessionGate,
    TokenTrace,
    difficulty_report,
    subgoal_mean,
)
from fi.alk.trainer_adapters._core import (
    RunStopped,
    group_advantages,
    label,
    neutral_rewards,
)
from fi.alk.trainer_adapters.tito import MASK_KEY

ENV = "retail@retail_base"


@pytest.fixture(autouse=True)
def _fresh_gate():
    SessionGate._reset_for_tests()
    yield
    SessionGate._reset_for_tests()


def _result(
    reward: float | None, graded: bool = True, sub_goals: dict | None = None
) -> EpisodeResult:
    return EpisodeResult(
        reward=reward,
        graded=graded,
        status="passed" if graded else "errored",
        sub_goals=sub_goals,
    )


# --- labels, shaping, difficulty --------------------------------------------------------------------------------


def test_label_is_none_for_ungraded_never_zero() -> None:
    assert label(_result(None, graded=False)) is None
    assert label(_result(None, graded=True)) is None
    assert label(_result(0.0)) == 0.0
    assert label(None) is None


@pytest.mark.parametrize(
    ("result", "expected"),
    [
        (_result(1.0, sub_goals={"a": True, "b": True}), 1.0),
        (_result(0.0, sub_goals={"a": True, "b": False, "c": False, "d": True}), 0.5),
        (
            _result(0.0, sub_goals={"a": True, "b": None, "c": False}),
            0.5,
        ),  # undecided left out
        (_result(0.0, sub_goals={"a": None}), None),  # nothing decided
        (_result(1.0, sub_goals={}), None),
        (_result(1.0, sub_goals=None), None),
        (
            _result(None, graded=False, sub_goals={"a": True}),
            None,
        ),  # no label: dropped, not shaped
        (
            _result(0.0, sub_goals={"a": True, "b": True, "c": None}),
            0.0,
        ),  # server failed it (a duplicate write) though every decided sub-goal read met
        (
            _result(
                None,
                graded=False,
                sub_goals={"a": True, "b": True, "c": True, "d": False},
            ),
            None,
        ),  # 3 of 4 met but ungraded: dropped
        (_result(0.0, sub_goals={"a": True, "b": True, "c": True, "d": False}), 0.75),
    ],
)
def test_subgoal_mean(result, expected) -> None:
    assert subgoal_mean(result) == expected


def test_difficulty_report_flags_tasks_outside_the_band_and_never_scores_ungraded_as_fails() -> (
    None
):
    attempts = (
        [("easy", _result(1.0))] * 9
        + [("easy", _result(0.0))]
        + [("hard", _result(0.0))] * 40
        + [("good", _result(1.0))] * 3
        + [("good", _result(0.0))] * 7
        + [("judge_down", _result(None, graded=False))] * 5
        + [("good", _result(None, graded=False))] * 50
    )
    rows = {r.task: r for r in difficulty_report(attempts)}
    assert rows["easy"].flag == "too_easy" and rows["easy"].pass_rate == 0.9
    assert rows["hard"].flag == "too_hard" and rows["hard"].pass_rate == 0.0
    assert (
        rows["good"].flag is None
        and rows["good"].pass_rate == 0.3
        and rows["good"].attempts == 60
    )
    assert (
        rows["judge_down"].flag == "no_graded_attempts"
        and rows["judge_down"].pass_rate is None
    )


# --- tokens in, tokens out --------------------------------------------------------------------------------------


def test_token_trace_masks_by_who_produced_each_token() -> None:
    trace = TokenTrace()
    trace.add_prompt([1, 2, 3])
    trace.add_model([10, 11], [-0.1, -0.2])
    trace.add_environment([20, 21, 22])
    trace.add_model([12], [-0.3])
    out = trace.as_dict()
    assert out["prompt_ids"] == [1, 2, 3]
    assert out["completion_ids"] == [10, 11, 20, 21, 22, 12]
    assert out[MASK_KEY] == [1, 1, 0, 0, 0, 1]
    assert out["logprobs"] == [-0.1, -0.2, 0.0, 0.0, 0.0, -0.3]
    trace.drop()
    assert trace.as_dict()[MASK_KEY] == [0] * 6
    with pytest.raises(ValueError):
        trace.add_prompt([4])
    with pytest.raises(ValueError):
        TokenTrace().add_model([1, 2], [-0.1])


# --- an unlabelled sample moves no one else's advantage ----------------------------------------------------------


def _centred(totals: list[float]) -> list[float]:
    mean = sum(totals) / len(totals)
    return [t - mean for t in totals]


def test_tinker_neutral_reward_leaves_the_graded_advantages_unchanged() -> None:
    steps = [0.0, -1.0, 0.0, 0.0]  # sample 1 had a parse-failure penalty
    labels = [1.0, None, 0.0, 1.0]
    totals = [s + r for s, r in zip(steps, neutral_rewards(steps, labels))]
    with_dropped = _centred(totals)
    without = _centred([1.0, 0.0, 1.0])
    assert with_dropped[1] == pytest.approx(0.0)
    assert [with_dropped[0], with_dropped[2], with_dropped[3]] == pytest.approx(without)
    assert neutral_rewards([0.0, 0.0], [None, None]) == [0.0, 0.0]


def test_verl_estimator_math_leaves_the_dead_sample_out_of_mean_and_std() -> None:
    scores, groups = [1.0, 0.0, 0.0, 1.0, 1.0], ["a", "a", "a", "a", "b"]
    live = [True, False, True, True, True]
    got = group_advantages(scores, live, groups)
    expected_a = group_advantages([1.0, 0.0, 1.0], [True] * 3, ["a"] * 3)
    assert got[1] == 0.0
    assert [got[0], got[2], got[3]] == pytest.approx(expected_a)
    assert got[4] == pytest.approx(0.0), "a one-sample group gets 0, as GRPO gives it"
    ref = torch.tensor([1.0, 0.0, 1.0])
    assert expected_a == pytest.approx(
        ((ref - ref.mean()) / (ref.std() + 1e-6)).tolist()
    )


def test_trl_none_reward_is_out_of_the_group_mean_and_std() -> None:
    """H2. Mirrors TRL 1.19 ``grpo_trainer.py`` (None->NaN at 1745, unscorable_mask and nanmean/nanstd at 2926-2944,
    nan_to_num at 2981) with one reward column, the adapter's ``get_reward``."""

    def advantages(values: list[float | None]) -> list[float]:
        per_func = torch.tensor([[float("nan") if v is None else v] for v in values])
        unscorable = torch.isnan(per_func).all(dim=1)
        rewards = per_func.nansum(dim=1)
        rewards[unscorable] = torch.nan
        mean = torch.nanmean(rewards)
        live = rewards[~torch.isnan(rewards)]
        std = live.std()
        return torch.nan_to_num((rewards - mean) / (std + 1e-4), nan=0.0).tolist()

    with_none = advantages([1.0, None, 0.0, 1.0])
    without = advantages([1.0, 0.0, 1.0])
    assert with_none[1] == 0.0
    assert [with_none[0], with_none[2], with_none[3]] == pytest.approx(without)
    as_zero = advantages([1.0, 0.0, 0.0, 1.0])
    assert as_zero[0] != pytest.approx(without[0]), (
        "a 0.0 in place of None would have moved the others"
    )


# --- TRL ----------------------------------------------------------------------------------------------------------


def _trl_env(service: Service, **options: Any):
    from fi.alk.trainer_adapters.trl import environment_factory

    cls = environment_factory(
        ENV, transport=service, keepalive_seconds=None, **KEYS, **options
    )
    return cls()


def test_trl_environment_runs_an_episode_and_returns_its_reward() -> None:
    service = Service(reward=1.0)
    env = _trl_env(service)
    assert "Refund order" in env.reset(task="h1")
    assert json.loads(env.refund(order_id="ORD-1")) == {"refunded": True}
    assert not hasattr(type(env), TERMINAL), (
        "the terminal tool is called by get_reward, not by the model"
    )
    assert env.get_reward() == 1.0
    assert service.paths()[-2:] == ["delete", "delete_session"]


def test_trl_tools_have_a_schema_transformers_can_read() -> None:
    from transformers.utils import get_json_schema

    env = _trl_env(Service())
    schema = get_json_schema(type(env).refund)
    assert schema["function"]["name"] == "refund"
    assert schema["function"]["parameters"]["required"] == ["order_id"]
    assert (
        schema["function"]["parameters"]["properties"]["order_id"]["type"] == "string"
    )


def test_trl_ungraded_is_none() -> None:
    env = _trl_env(Service(reward=None, graded=False))
    env.reset(task="h1")
    assert env.get_reward() is None


def test_trl_lost_session_drops_the_sample() -> None:
    service = Service()
    env = _trl_env(service)
    env.reset(task="h1")
    service.refuse_call = (410, {"error": "session_expired", "message": "idle"})
    assert env.refund(order_id="ORD-1").startswith("error:")
    assert env.get_reward() is None and env.dropped.reason == "session_expired"
    assert service.paths()[-1] == "delete_session"


def test_trl_refused_key_and_cancelled_run_reach_the_trainer() -> None:
    service = Service()
    env = _trl_env(service)
    service.refuse["/create"] = (401, {"error": "unauthorized"})
    with pytest.raises(Exception) as refused:
        env.reset(task="h1")
    assert getattr(refused.value, "status", None) == 401
    service.refuse.clear()
    env.reset(task="h1")
    service.refuse_call = (410, {"error": "session_cancelled"})
    with pytest.raises(RunStopped):
        env.refund(order_id="ORD-1")


def test_trl_an_isolation_outage_stops_the_run_instead_of_dropping_every_sample() -> None:
    from fi.alk.trainer import TrainerError

    service = Service()
    env = _trl_env(service)
    env.reset(task="h1")
    service.refuse_call = (
        410,
        {"error": "sandbox_isolation_unavailable", "message": "rebuild the E2B template"},
    )
    with pytest.raises(TrainerError) as stopped:
        env.refund(order_id="ORD-1")
    assert stopped.value.code == "sandbox_isolation_unavailable"


# --- stand-ins for verl 0.9.0 and tinker-cookbook 0.8.0 ---------------------------------------------------------


def _install(monkeypatch, name: str, **attrs: Any) -> None:
    module = types.ModuleType(name)
    module.__dict__.update(attrs)
    monkeypatch.setitem(sys.modules, name, module)


@pytest.fixture
def tinker(monkeypatch):
    @dataclass
    class MessageStepResult:
        reward: float
        episode_done: bool
        next_messages: list
        metrics: dict = field(default_factory=dict)
        logs: dict = field(default_factory=dict)

    class EnvFromMessageEnv:
        def __init__(self, renderer, message_env, **_):
            self.renderer, self.message_env = renderer, message_env

    for pkg in ("tinker_cookbook", "tinker_cookbook.rl"):
        _install(monkeypatch, pkg)
    _install(
        monkeypatch,
        "tinker_cookbook.rl.message_env",
        MessageEnv=object,
        MessageStepResult=MessageStepResult,
        EnvFromMessageEnv=EnvFromMessageEnv,
    )
    _install(
        monkeypatch,
        "tinker_cookbook.rl.types",
        PARSE_ERROR_MASKED_METRIC_KEY="parse_error_masked",
        EnvGroupBuilder=object,
    )
    monkeypatch.delitem(sys.modules, "fi.alk.trainer_adapters.tinker", raising=False)
    return importlib.import_module("fi.alk.trainer_adapters.tinker")


class _Renderer:
    def create_conversation_prefix_with_tools(self, tools, system_prompt=""):
        return [{"role": "system", "content": json.dumps([t["name"] for t in tools])}]


def _tool_call(name: str, arguments: dict) -> Any:
    return SimpleNamespace(
        id="c1", function=SimpleNamespace(name=name, arguments=json.dumps(arguments))
    )


async def _tinker_rollout(tinker, service: Service, *, end: bool = True):
    env = tinker.FutureAgiMessageEnv(
        ENV,
        _Renderer(),
        {"task": "h1"},
        gate=SessionGate.for_process(),
        sdk_options={
            "transport": AsyncService(service),
            "keepalive_seconds": None,
            **KEYS,
        },
    )
    await env.initial_observation()
    step = await env.step(
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [_tool_call("refund", {"order_id": "1"})],
        }
    )
    if not step.episode_done and end:
        step = await env.step({"role": "assistant", "content": "done"})
    return env, step


def test_tinker_episode_ends_with_its_label(tinker) -> None:
    env, step = asyncio.run(_tinker_rollout(tinker, Service(reward=1.0)))
    assert step.episode_done and env.label == 1.0 and env.dropped is None
    assert [m["role"] for m in env.history[:3]] == [
        "system",
        "user",
        "assistant",
    ] and env.history[3] == {
        "role": "tool",
        "content": json.dumps({"refunded": True}),
        "tool_call_id": "c1",
        "name": "refund",
    }


def test_tinker_group_masks_and_neutralises_an_ungraded_sample(tinker) -> None:
    graded = [
        asyncio.run(_tinker_rollout(tinker, Service(reward=r)))[0] for r in (1.0, 0.0)
    ]
    ungraded, _ = asyncio.run(
        _tinker_rollout(tinker, Service(reward=None, graded=False))
    )
    assert ungraded.label is None
    envs = [SimpleNamespace(message_env=e) for e in (*graded, ungraded)]
    trajectories = [
        SimpleNamespace(transitions=[SimpleNamespace(reward=0.0, metrics={})])
        for _ in envs
    ]
    builder = tinker.FutureAgiEnvGroupBuilder(
        ENV, _Renderer(), {"task": "h1"}, group_size=3
    )
    rewards = asyncio.run(builder.compute_group_rewards(trajectories, envs))
    assert [r for r, _ in rewards] == [1.0, 0.0, 0.5]
    assert trajectories[2].transitions[0].metrics == {"parse_error_masked": 1.0}
    assert trajectories[0].transitions[0].metrics == {}


def test_tinker_lost_session_is_dropped_and_refused_key_raises(tinker) -> None:
    service = Service()
    service.refuse_call = (410, {"error": "sandbox_lost"})
    env, step = asyncio.run(_tinker_rollout(tinker, service))
    assert (
        step.episode_done and env.label is None and env.dropped.reason == "sandbox_lost"
    )
    assert service.paths()[-1] == "delete_session"
    refused = Service()
    refused.refuse["/create"] = (403, {"error": "test_split_refused"})
    with pytest.raises(Exception) as error:
        asyncio.run(_tinker_rollout(tinker, refused))
    assert getattr(error.value, "code", None) == "test_split_refused"


@pytest.fixture
def verl(monkeypatch):
    registered: dict[str, Any] = {}

    class AgentLoopBase:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    class Parser:
        async def extract_tool_calls(self, ids, tools=None):
            if 11 in ids:
                return "", [
                    SimpleNamespace(name="refund", arguments='{"order_id": "ORD-1"}')
                ]
            return "", []

    for pkg in (
        "verl",
        "verl.experimental",
        "verl.experimental.agent_loop",
        "verl.trainer",
        "verl.trainer.ppo",
    ):
        _install(monkeypatch, pkg)
    _install(
        monkeypatch,
        "verl.experimental.agent_loop.agent_loop",
        AgentLoopBase=AgentLoopBase,
        AgentLoopMetrics=lambda: {},
        AgentLoopOutput=lambda **kw: SimpleNamespace(**kw),
        register=lambda name: lambda cls: registered.setdefault(name, cls),
    )
    _install(
        monkeypatch,
        "verl.experimental.agent_loop.tool_parser",
        ToolParser=SimpleNamespace(get_tool_parser=lambda fmt, tok: Parser()),
    )
    _install(
        monkeypatch,
        "verl.trainer.ppo.core_algos",
        register_adv_est=lambda name: lambda fn: registered.setdefault(name, fn),
    )
    monkeypatch.delitem(sys.modules, "fi.alk.trainer_adapters.verl", raising=False)
    module = importlib.import_module("fi.alk.trainer_adapters.verl")
    module.registered = registered
    return module


def _verl_loop(verl, service: Service):
    turns = iter(
        [
            SimpleNamespace(token_ids=[11, 12], log_probs=[-0.1, -0.2]),
            SimpleNamespace(token_ids=[13], log_probs=[-0.3]),
        ]
    )

    async def generate(**_):
        return next(turns)

    async def apply_chat_template(messages, tools=None, remove_system_prompt=False):
        return [7, 7] if remove_system_prompt else [1, 2, 3]

    verl.FutureAgiAgentLoop.sdk_options = {
        "transport": AsyncService(service),
        "keepalive_seconds": None,
        **KEYS,
    }
    loop = verl.FutureAgiAgentLoop(
        rollout_config=SimpleNamespace(
            response_length=64, multi_turn=SimpleNamespace(format="hermes")
        ),
        tokenizer=SimpleNamespace(eos_token_id=0),
        server_manager=SimpleNamespace(generate=generate),
        turn_separator=[],
        apply_chat_template=apply_chat_template,
    )
    info = {"fi_environment": ENV, "fi_task": "h1"}
    return asyncio.run(loop.run({}, extra_info=info))


def test_verl_loop_trains_only_on_sampled_tokens_and_registers(verl) -> None:
    out = _verl_loop(verl, Service(reward=1.0))
    assert set(verl.registered) == {"futureagi", "fi_grpo"}
    assert out.prompt_ids == [1, 2, 3]
    assert out.response_ids == [11, 12, 7, 7, 13]
    assert out.response_mask == [1, 1, 0, 0, 1]
    assert out.reward_score == 1.0 and out.extra_fields == {"fi_graded": True}


def test_verl_ungraded_and_lost_samples_are_fully_masked(verl) -> None:
    out = _verl_loop(verl, Service(reward=None, graded=False))
    assert out.extra_fields == {"fi_graded": False} and set(out.response_mask) == {0}
    lost = Service()
    lost.refuse_call = (410, {"error": "session_expired"})
    out = _verl_loop(verl, lost)
    assert out.extra_fields == {"fi_graded": False} and set(out.response_mask) == {0}
    assert lost.paths()[-1] == "delete_session"
    refused = Service()
    refused.refuse["/create"] = (401, {"error": "unauthorized"})
    with pytest.raises(Exception) as error:
        _verl_loop(verl, refused)
    assert getattr(error.value, "status", None) == 401


def test_verl_fi_grpo_estimator_on_tensors(verl) -> None:
    rewards = torch.tensor([[0.0, 1.0], [0.0, 0.0], [0.0, 0.0], [0.0, 1.0]])
    mask = torch.tensor([[1, 1], [0, 0], [1, 1], [1, 1]])
    adv, _ = verl.compute_fi_grpo_advantage(rewards, mask, index=["a"] * 4)
    assert adv[1].tolist() == [0.0, 0.0]
    expected = group_advantages([1.0, 0.0, 1.0], [True] * 3, ["a"] * 3)
    assert [adv[0, 0].item(), adv[2, 0].item(), adv[3, 0].item()] == pytest.approx(
        expected
    )


# --- one session cap per process ---------------------------------------------------------------------------------


def test_two_adapter_instances_share_one_process_cap() -> None:
    from fi.alk.trainer_adapters.trl import environment_factory

    first = environment_factory(ENV, tools=[], transport=Service(), **KEYS)
    second = environment_factory("other@base", tools=[], transport=Service(), **KEYS)
    assert first.gate is second.gate and first.gate.limit == 12
    with pytest.warns(UserWarning):
        third = environment_factory(
            ENV, tools=[], max_concurrent_sessions=5, transport=Service(), **KEYS
        )
    assert third.gate is first.gate and first.gate.limit == 5, (
        "a lower cap must reach classes made before it"
    )

    gate_a, gate_b = SessionGate.for_process(5), SessionGate.for_process(5)

    async def hold(gate):
        async with gate.slot():
            await asyncio.sleep(0.01)

    async def go():
        await asyncio.gather(*(hold(gate_a if i % 2 else gate_b) for i in range(30)))

    asyncio.run(go())
    assert gate_a is gate_b and gate_a.peak == 5


def test_threads_and_event_loops_share_one_count() -> None:
    import threading
    import time

    gate = SessionGate.for_process(4)
    stop = threading.Event()

    def hold_sync():
        with gate.sync_slot():
            stop.wait(0.2)

    threads = [threading.Thread(target=hold_sync) for _ in range(3)]
    for t in threads:
        t.start()
    time.sleep(0.05)

    async def hold_async():
        async with gate.slot():
            await asyncio.sleep(0.05)

    async def go():
        await asyncio.gather(*(hold_async() for _ in range(6)))

    asyncio.run(go())
    for t in threads:
        t.join()
    assert gate.peak == 4 and gate.active == 0


def test_a_tool_whose_argument_is_a_python_keyword_is_skipped_with_a_warning() -> None:
    from fi.alk.trainer_adapters.trl import environment_factory

    tools = [
        {"name": "book", "input_schema": {"properties": {"from": {"type": "string"}}}},
        {"name": "class", "input_schema": {}},
        {
            "name": "refund",
            "input_schema": {"properties": {"order_id": {"type": "string"}}},
        },
    ]
    with pytest.warns(UserWarning) as caught:
        cls = environment_factory(ENV, tools=tools, transport=Service(), **KEYS)
    assert hasattr(cls, "refund") and not hasattr(cls, "book")
    assert len(caught) == 2


def test_a_cap_above_the_org_limit_warns() -> None:
    with pytest.warns(UserWarning, match="20 live sessions"):
        SessionGate(32)


# --- review round 1 ----------------------------------------------------------------------------------------------


def test_trl_reset_order_past_the_cap_refuses_instead_of_hanging() -> None:
    """TRL resets the whole generation batch on one thread before any get_reward frees a slot."""
    import threading

    from fi.alk.trainer import TrainerError

    service = Service(reward=1.0)
    envs = [_trl_env(service, max_concurrent_sessions=2) for _ in range(3)]
    probed = service.paths().count(
        "create_session"
    )  # environment_factory reads the tool list once per class
    outcome: dict[str, Any] = {}

    def batch():
        try:
            for env in envs:
                env.reset(task="h1")
        except TrainerError as error:
            outcome["error"] = error

    worker = threading.Thread(target=batch, daemon=True)
    worker.start()
    worker.join(timeout=5.0)
    assert not worker.is_alive(), (
        "reset waited for a slot only this same thread could free"
    )
    error = outcome["error"]
    assert error.code == "max_concurrent_sessions_exceeded"
    assert "per_device_train_batch_size x steps_per_generation" in str(
        error
    ) and "max_concurrent_sessions=2" in str(error)
    assert "use up to 8 by default, so keep training at most 12" in str(error)
    assert service.paths().count("create_session") - probed == 2, (
        "the refused rollout opened no session"
    )
    assert envs[0].get_reward() == 1.0
    assert "Refund order" in envs[2].reset(task="h1"), (
        "a slot freed by get_reward is taken again"
    )


def test_tinker_cleanup_closes_an_episode_the_cookbook_ended_itself(tinker) -> None:
    service = Service()
    builder = tinker.FutureAgiEnvGroupBuilder(
        ENV,
        _Renderer(),
        {"task": "h1"},
        group_size=2,
        sdk_options={
            "transport": AsyncService(service),
            "keepalive_seconds": None,
            **KEYS,
        },
    )

    async def go():
        envs = await builder.make_envs()
        for env in envs:
            await env.message_env.initial_observation()
        # EnvFromMessageEnv ends both (max tokens, parse error) without stepping the message envs again.
        gate = envs[0].message_env.gate
        held = gate.active
        await builder.cleanup()
        await builder.cleanup()  # idempotent
        return envs, held, gate.active

    envs, held, after = asyncio.run(go())
    assert (held, after) == (2, 0)
    assert (
        service.paths().count("delete_session") == 2
        and service.paths().count("delete") == 2
    )
    assert [(e.message_env.label, e.message_env.dropped.reason) for e in envs] == [
        (None, "ended_by_trainer")
    ] * 2


def test_tinker_and_verl_drop_a_refused_terminal_tool(tinker, verl) -> None:
    refused = Service()
    refused.terminal = lambda: {"ok": False, "error": "episode_finished"}
    env, step = asyncio.run(_tinker_rollout(tinker, refused))
    assert (
        step.episode_done
        and env.label is None
        and env.dropped.reason == "terminal_refused"
    )
    again = Service()
    again.terminal = lambda: {"ok": False, "error": "episode_finished"}
    out = _verl_loop(verl, again)
    assert out.extra_fields == {"fi_graded": False} and set(out.response_mask) == {0}


@pytest.mark.parametrize(
    ("num_workers", "override", "expected"),
    [
        (8, None, 1),
        (4, None, 3),
        (1, None, 12),
        (40, None, 1),
        (None, None, 12),
        (8, 3, 3),
    ],
)
def test_verl_splits_the_org_cap_across_agent_loop_workers(
    verl, num_workers, override, expected
) -> None:
    agent = SimpleNamespace(num_workers=num_workers)
    loop = verl.FutureAgiAgentLoop(
        rollout_config=SimpleNamespace(
            response_length=64, multi_turn=SimpleNamespace(format="hermes"), agent=agent
        ),
        tokenizer=SimpleNamespace(eos_token_id=0),
        max_concurrent_sessions=override,
    )
    assert loop.gate.limit == expected


def test_trl_and_tinker_default_to_trainings_12_of_the_orgs_20(tinker) -> None:
    """Test evaluations use up to 8 of the organisation's 20 by default, so a trainer plans for the other 12."""
    from fi.alk.trainer_adapters.trl import environment_factory

    assert (
        environment_factory(ENV, tools=[], transport=Service(), **KEYS).gate.limit == 12
    )
    SessionGate._reset_for_tests()
    builder = tinker.FutureAgiEnvGroupBuilder(
        ENV, _Renderer(), {"task": "h1"}, group_size=1
    )
    envs = asyncio.run(builder.make_envs())
    assert envs[0].message_env.gate.limit == 12
