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
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import pytest
from trainer_fakes import KEYS, TERMINAL, AsyncService, Service

from fi.alk.trainer import EpisodeResult, TrainerError
from fi.alk.trainer_adapters import (
    SessionGate,
    TokenTrace,
    difficulty_report,
    subgoal_mean,
)
from fi.alk.trainer_adapters._core import (
    CONSECUTIVE_DROPS_CODE,
    Dropped,
    RunStopped,
    classify,
    group_advantages,
    label,
    neutral_rewards,
)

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
    assert trace.prompt_ids == [1, 2, 3]
    assert trace.completion_ids == [10, 11, 20, 21, 22, 12]
    assert trace.mask == [1, 1, 0, 0, 0, 1]
    assert trace.logprobs == [-0.1, -0.2, 0.0, 0.0, 0.0, -0.3]
    trace.drop()
    assert trace.mask == [0] * 6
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
    torch = pytest.importorskip("torch")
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
    """H2. Drives ``FutureAgiEnvironment.get_reward()`` across graded and ungraded/lost episodes, then mirrors
    TRL 1.19 ``grpo_trainer.py`` (None->NaN, unscorable_mask, nanmean/nanstd, nan_to_num)."""
    torch = pytest.importorskip("torch")

    def run_trl_reward(service: Service) -> float | None:
        env = _trl_env(service)
        env.reset(task="h1")
        env._call("refund", {"order_id": "ORD-1"})
        return env.get_reward()

    lost = Service()
    lost.refuse_call = (410, {"error": "session_expired"})
    values = [
        run_trl_reward(Service(reward=1.0)),
        run_trl_reward(Service(reward=None, graded=False)),
        run_trl_reward(lost),
        run_trl_reward(Service(reward=0.0)),
        run_trl_reward(Service(reward=1.0)),
    ]
    assert values == [1.0, None, None, 0.0, 1.0]

    def advantages(vals: list[float | None]) -> list[float]:
        per_func = torch.tensor([[float("nan") if v is None else v] for v in vals])
        unscorable = torch.isnan(per_func).all(dim=1)
        rewards = per_func.nansum(dim=1)
        rewards[unscorable] = torch.nan
        mean = torch.nanmean(rewards)
        live = rewards[~torch.isnan(rewards)]
        std = live.std()
        return torch.nan_to_num((rewards - mean) / (std + 1e-4), nan=0.0).tolist()

    with_none = advantages(values)
    without = advantages([1.0, 0.0, 1.0])
    assert with_none[1] == 0.0 and with_none[2] == 0.0
    assert [with_none[0], with_none[3], with_none[4]] == pytest.approx(without)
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
    assert hasattr(type(env), TERMINAL), (
        "the terminal tool is exposed to the model on the environment class"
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
    assert env.refund(order_id="ORD-1") == "error: the episode ended"
    with pytest.raises(RunStopped):
        env.get_reward()


def test_trl_an_isolation_outage_stops_the_run_instead_of_dropping_every_sample() -> (
    None
):
    from fi.alk.trainer import TrainerError

    service = Service()
    env = _trl_env(service)
    env.reset(task="h1")
    service.refuse_call = (
        410,
        {
            "error": "sandbox_isolation_unavailable",
            "message": "rebuild the E2B template",
        },
    )
    assert env.refund(order_id="ORD-1") == "error: the episode ended"
    with pytest.raises(TrainerError) as stopped:
        env.get_reward()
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
        config=SimpleNamespace(algorithm=SimpleNamespace(adv_estimator="fi_grpo")),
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
    assert out.reward_score == 1.0
    assert out.extra_fields == {"fi_graded": True}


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
    torch = pytest.importorskip("torch")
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
    assert hasattr(cls, "class_")
    assert len(caught) == 1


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
        config=SimpleNamespace(algorithm=SimpleNamespace(adv_estimator="fi_grpo")),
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


def test_act_and_trl_call_do_not_collide_with_tool_or_spoof_action_id() -> None:
    """P1.1: model args containing 'tool' or '_action_id' neither raise TypeError nor spoof task_id."""
    from fi.alk.trainer_adapters._core import act

    svc = Service()
    env = _trl_env(svc)
    env.reset(task="h1")
    obs = env._call(
        "refund", {"tool": "shadow", "_action_id": "spoofed", "order_id": "ORD-1"}
    )
    assert "refunded" in obs
    env.get_reward()
    call_body = next(body for url, body in svc.calls if url.endswith("/call"))
    assert call_body["input"] == {
        "tool": "shadow",
        "_action_id": "spoofed",
        "order_id": "ORD-1",
    }
    assert call_body["task_id"] != "spoofed"

    async def run_act() -> None:
        from fi.alk import trainer_async as rl

        asvc = AsyncService()
        async with rl.async_episode(
            ENV, index=0, transport=asvc, keepalive_seconds=None, **KEYS
        ) as ep:
            text, ended = await act(
                ep,
                "refund",
                '{"tool": "shadow", "_action_id": "spoofed", "order_id": "ORD-1"}',
            )
            assert "refunded" in text and ended is False
        body = next(b for url, b in asvc.inner.calls if url.endswith("/call"))
        assert body["input"] == {
            "tool": "shadow",
            "_action_id": "spoofed",
            "order_id": "ORD-1",
        }
        assert body["task_id"] != "spoofed"

    asyncio.run(run_act())


def test_adapters_drop_on_502_503_504_and_transport_errors(verl, tinker) -> None:
    """P1.2: 502/503/504 on /create and ReadTimeout on /prompt drop the episode rather than crashing."""
    import httpx
    import requests

    # TRL: 502 on /create drops instead of raising
    bad_gw = Service()
    env = _trl_env(bad_gw)
    bad_gw.refuse["/create"] = (502, {"detail": "bad gateway"})
    assert env.reset(task="h1") is None
    assert env.dropped is not None and env.dropped.reason == "transport_error"
    assert env.get_reward() is None

    # TRL: ReadTimeout on /prompt (even after retry) drops instead of raising
    timeout_svc = Service()
    env2 = _trl_env(timeout_svc)
    orig_req = timeout_svc.request

    def always_timeout(method, url, **kwargs):
        if url.endswith("/prompt"):
            raise requests.ReadTimeout("read timed out")
        return orig_req(method, url, **kwargs)

    timeout_svc.request = always_timeout  # type: ignore[method-assign]
    assert env2.reset(task="h1") is None
    assert env2.dropped is not None and env2.dropped.reason == "transport_error"
    assert env2.get_reward() is None

    # veRL: httpx.ReadTimeout on /prompt drops cleanly
    verl_timeout = Service()
    orig_vreq = verl_timeout.request

    def verl_always_timeout(method, url, **kwargs):
        if url.endswith("/prompt"):
            raise httpx.ReadTimeout("async read timed out")
        return orig_vreq(method, url, **kwargs)

    verl_timeout.request = verl_always_timeout  # type: ignore[method-assign]
    out = _verl_loop(verl, verl_timeout)
    assert out.extra_fields == {"fi_graded": False} and set(out.response_mask) == {0}


def test_verl_worker_registration_config_and_fail_fast_non_fi_grpo(verl) -> None:
    """P1.3: bundled agent_loop_config.yaml + register_verl() hook + fail-fast when adv_estimator != fi_grpo."""
    from pathlib import Path

    import yaml

    cfg_path = Path(verl.AGENT_LOOP_CONFIG_PATH)
    assert cfg_path.is_file()
    entries = yaml.safe_load(cfg_path.read_text())
    assert entries == [
        {
            "name": "futureagi",
            "_target_": "fi.alk.trainer_adapters.verl.FutureAgiAgentLoop",
        }
    ]
    verl.register_verl()
    assert set(verl.registered) == {"futureagi", "fi_grpo"}

    for bad_cfg in (
        None,
        SimpleNamespace(algorithm=SimpleNamespace(adv_estimator="grpo")),
    ):
        with pytest.raises(ValueError, match="fi_grpo"):
            verl.FutureAgiAgentLoop(
                config=bad_cfg,
                rollout_config=SimpleNamespace(
                    response_length=64, multi_turn=SimpleNamespace(format="hermes")
                ),
                tokenizer=SimpleNamespace(eos_token_id=0),
            )


def test_trl_and_tinker_close_session_even_when_classify_raises(tinker) -> None:
    """P2.1: fatal errors in classify() still close the episode and release SessionGate."""
    SessionGate._reset_for_tests()
    refused = Service()
    env = _trl_env(refused, max_concurrent_sessions=1)
    refused.refuse["/create"] = (401, {"error": "unauthorized"})
    with pytest.raises(Exception) as err:
        env.reset(task="h1")
    assert getattr(err.value, "status", None) == 401
    with env.gate.claim("slot leaked"):
        pass

    async def run_tinker() -> None:
        SessionGate._reset_for_tests()
        asvc = AsyncService()
        asvc.inner.refuse_call = (410, {"error": "session_cancelled"})
        builder = tinker.FutureAgiEnvGroupBuilder(
            ENV,
            _Renderer(),
            {"task": "h1"},
            group_size=1,
            max_concurrent_sessions=1,
            sdk_options={"transport": asvc, "keepalive_seconds": None, **KEYS},
        )
        [tinker_env] = await builder.make_envs()
        msg_env = tinker_env.message_env
        await msg_env.initial_observation()
        with pytest.raises(RunStopped):
            await msg_env.step(
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [_tool_call("refund", {"order_id": "1"})],
                }
            )
        async with msg_env.gate.slot():
            pass
        assert asvc.inner.paths()[-1] == "delete_session"

    asyncio.run(run_tinker())


def test_verl_response_logprobs_is_none_when_server_returns_none(verl) -> None:
    """P2.3: response_logprobs is None (never padded 0.0s) when server omits log_probs."""
    trace = TokenTrace()
    trace.add_prompt([1, 2])
    trace.add_model([10, 11], None)
    trace.add_environment([20])
    assert trace.response_logprobs is None

    turns = iter([SimpleNamespace(token_ids=[13], log_probs=None)])

    async def generate(**_):
        return next(turns)

    async def apply_chat_template(messages, tools=None, remove_system_prompt=False):
        return [7, 7] if remove_system_prompt else [1, 2, 3]

    verl.FutureAgiAgentLoop.sdk_options = {
        "transport": AsyncService(Service(reward=1.0)),
        "keepalive_seconds": None,
        **KEYS,
    }
    loop = verl.FutureAgiAgentLoop(
        config=SimpleNamespace(algorithm=SimpleNamespace(adv_estimator="fi_grpo")),
        rollout_config=SimpleNamespace(
            response_length=64, multi_turn=SimpleNamespace(format="hermes")
        ),
        tokenizer=SimpleNamespace(eos_token_id=0),
        server_manager=SimpleNamespace(generate=generate),
        turn_separator=[],
        apply_chat_template=apply_chat_template,
    )
    out = asyncio.run(loop.run({}, extra_info={"fi_environment": ENV, "fi_task": "h1"}))
    assert out.response_logprobs is None


def test_verl_conversational_speech_tool_prompt_and_reward_fn(verl) -> None:
    """P2.6: veRL prepends speech-tool system prompt, forwards plain text to speech_tool, and runs reward_fn."""
    svc = Service(reward=0.5)
    orig_req = svc.request

    def with_speech(method, url, **kwargs):
        status, body = orig_req(method, url, **kwargs)
        if "/task_tools" in url and isinstance(body, dict):
            body["speech_tool"] = {"name": "say"}
        return status, body

    svc.request = with_speech  # type: ignore[method-assign]
    asvc = AsyncService(svc)
    seen_messages: list[list[dict[str, Any]]] = []
    turns = iter(
        [
            SimpleNamespace(token_ids=[99], log_probs=[-0.1]),
            SimpleNamespace(token_ids=[13], log_probs=[-0.2]),
        ]
    )

    async def generate(**_):
        return next(turns)

    async def apply_chat_template(messages, tools=None, remove_system_prompt=False):
        if not remove_system_prompt:
            seen_messages.append(list(messages))
        return [7, 7] if remove_system_prompt else [1, 2, 3]

    verl.FutureAgiAgentLoop.sdk_options = {
        "transport": asvc,
        "keepalive_seconds": None,
        **KEYS,
    }
    loop = verl.FutureAgiAgentLoop(
        config=SimpleNamespace(algorithm=SimpleNamespace(adv_estimator="fi_grpo")),
        rollout_config=SimpleNamespace(
            response_length=64, multi_turn=SimpleNamespace(format="hermes")
        ),
        tokenizer=SimpleNamespace(
            eos_token_id=0, decode=lambda ids, **kw: "Hello!" if 99 in ids else ""
        ),
        server_manager=SimpleNamespace(generate=generate),
        turn_separator=[],
        apply_chat_template=apply_chat_template,
        reward_fn=lambda res: float(res.reward or 0.0) * 2.0,
    )
    out = asyncio.run(loop.run({}, extra_info={"fi_environment": ENV, "fi_task": "h1"}))
    assert seen_messages and seen_messages[0][0]["role"] == "system"
    assert "say" in seen_messages[0][0]["content"]
    assert any(
        url.endswith("/call")
        and body.get("name") == "say"
        and body.get("input") == {"message": "Hello!"}
        for url, body in svc.calls
    )
    assert out.reward_score == 1.0


def test_consecutive_drop_breaker_trips_and_resets_on_success() -> None:
    """R5-B1: consecutive drops trip SessionGate's breaker; a graded episode resets the streak."""
    gate = SessionGate(4, max_consecutive_drops=3)
    err = TrainerError("bad gateway", status=502)
    assert classify(err, gate=gate) == Dropped("transport_error")
    assert classify(err, gate=gate) == Dropped("transport_error")
    gate.record_success()
    assert classify(err, gate=gate) == Dropped("transport_error")
    assert classify(err, gate=gate) == Dropped("transport_error")
    with pytest.raises(TrainerError) as caught:
        classify(err, gate=gate)
    assert caught.value.code == CONSECUTIVE_DROPS_CODE


def test_trl_fatal_error_inside_tool_call_re_raises_from_get_reward() -> None:
    """R5-S2: a fatal error inside a TRL tool call does not leak to the model and raises in get_reward()."""
    from fi.alk.trainer_adapters import trl

    svc = Service(reward=1.0)
    svc.refuse_call = (401, {"error": "unauthorized", "message": "secret key bad"})
    Env = trl.environment_factory(
        ENV,
        tools=[
            {
                "name": "refund",
                "description": "refund",
                "input_schema": {"type": "object", "properties": {}},
            }
        ],
        transport=svc,
        keepalive_seconds=None,
        **KEYS,
    )
    env = Env()
    assert env.reset(task="h1") is not None
    obs = env._call("refund", {})
    assert obs == "error: the episode ended"
    assert "secret key bad" not in obs
    with pytest.raises(TrainerError) as caught:
        env.get_reward()
    assert caught.value.status == 401


def test_tinker_passes_system_prompt_uses_user_role_and_strips_think(tinker) -> None:
    """R5-S1, R5-S3, R5-N3: Tinker passes system_prompt=, strips <think>/<tool_call>, and appends user role."""
    svc = Service(reward=1.0)
    orig_req = svc.request

    def with_speech(method, url, **kwargs):
        status, body = orig_req(method, url, **kwargs)
        if "/task_tools" in url and isinstance(body, dict):
            body["speech_tool"] = {"name": "say"}
        return status, body

    svc.request = with_speech  # type: ignore[method-assign]
    captured_prompts: list[str] = []

    class CapturingRenderer(_Renderer):
        def create_conversation_prefix_with_tools(self, tools, system_prompt=""):
            captured_prompts.append(system_prompt)
            return [{"role": "system", "content": system_prompt}]

    builder = tinker.FutureAgiEnvGroupBuilder(
        ENV,
        CapturingRenderer(),
        {"task": "h1"},
        group_size=1,
        sdk_options={"transport": AsyncService(svc), "keepalive_seconds": None, **KEYS},
    )

    async def run_one():
        wrapped = (await builder.make_envs())[0]
        try:
            history = await wrapped.message_env.initial_observation()
            step = await wrapped.message_env.step(
                {
                    "role": "assistant",
                    "content": "<think>internal thought</think>Hello customer!<tool_call>bad</tool_call>",
                    "tool_calls": [],
                }
            )
            return history, step.next_messages
        finally:
            await builder.cleanup()

    history, next_messages = asyncio.run(run_one())
    assert len(captured_prompts) == 1 and "say" in captured_prompts[0]
    assert history[0]["role"] == "system" and "say" in history[0]["content"]
    assert len([m for m in history if m["role"] == "system"]) == 1
    assert any(
        url.endswith("/call")
        and body.get("name") == "say"
        and body.get("input") == {"message": "Hello customer!"}
        for url, body in svc.calls
    )
    assert next_messages[-1]["role"] == "user"


def test_verl_strips_think_and_unparsed_tool_call_before_speaking(verl) -> None:
    """R5-S3: veRL strips <think> and unparsed <tool_call> blocks before forwarding to speech_tool."""
    svc = Service(reward=1.0)
    orig_req = svc.request

    def with_speech(method, url, **kwargs):
        status, body = orig_req(method, url, **kwargs)
        if "/task_tools" in url and isinstance(body, dict):
            body["speech_tool"] = {"name": "say"}
        return status, body

    svc.request = with_speech  # type: ignore[method-assign]
    turns = iter(
        [
            SimpleNamespace(token_ids=[99], log_probs=[-0.1]),
            SimpleNamespace(token_ids=[13], log_probs=[-0.2]),
        ]
    )

    async def generate(**_):
        return next(turns)

    async def apply_chat_template(messages, tools=None, remove_system_prompt=False):
        return [7, 7] if remove_system_prompt else [1, 2, 3]

    verl.FutureAgiAgentLoop.sdk_options = {
        "transport": AsyncService(svc),
        "keepalive_seconds": None,
        **KEYS,
    }
    loop = verl.FutureAgiAgentLoop(
        config=SimpleNamespace(algorithm=SimpleNamespace(adv_estimator="fi_grpo")),
        rollout_config=SimpleNamespace(
            response_length=64, multi_turn=SimpleNamespace(format="hermes")
        ),
        tokenizer=SimpleNamespace(
            eos_token_id=0,
            decode=lambda ids, **kw: (
                '<think>secret plan</think>Hi there!<tool_call>{"bad": 1}</tool_call>'
                if 99 in ids
                else ""
            ),
        ),
        server_manager=SimpleNamespace(generate=generate),
        turn_separator=[],
        apply_chat_template=apply_chat_template,
    )
    asyncio.run(loop.run({}, extra_info={"fi_environment": ENV, "fi_task": "h1"}))
    assert any(
        url.endswith("/call")
        and body.get("name") == "say"
        and body.get("input") == {"message": "Hi there!"}
        for url, body in svc.calls
    )


def test_adapters_stream_create_session_error_classification(tinker) -> None:
    """R2: streaming /create_session 503 rl_admissions_closed and MissingSchema/SSLError raise; 502 drops as transport_error."""
    import httpx
    import requests

    from fi.alk.trainer import RequestsTransport
    from fi.alk.trainer_adapters import trl
    from fi.alk.trainer_async import HttpxAsyncTransport

    class _StreamResponse:
        def __init__(self, status_code: int, text: str) -> None:
            self.status_code = status_code
            self.text = text
            self.headers: dict[str, str] = {}

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def iter_lines(self, decode_unicode=True):
            return iter(())

    # 1. TRL (RequestsTransport): 503 rl_admissions_closed raises TrainerError
    sync_t = RequestsTransport()
    sync_t._session = type(
        "S",
        (),
        {
            "request": lambda self, *a, **k: _StreamResponse(
                503, '{"error": "rl_admissions_closed", "message": "closed"}'
            ),
            "close": lambda self: None,
        },
    )()  # type: ignore[assignment]
    Env = trl.environment_factory(
        ENV, tools=[], transport=sync_t, keepalive_seconds=None, **KEYS
    )
    with pytest.raises(TrainerError) as closed_err:
        Env().reset(task="h1")
    assert closed_err.value.code == "rl_admissions_closed"

    # 2. TRL (RequestsTransport): 502 drops as Dropped("transport_error")
    sync_t2 = RequestsTransport()
    sync_t2._session = type(
        "S",
        (),
        {
            "request": lambda self, *a, **k: _StreamResponse(502, "bad gateway"),
            "close": lambda self: None,
        },
    )()  # type: ignore[assignment]
    Env2 = trl.environment_factory(
        ENV, tools=[], transport=sync_t2, keepalive_seconds=None, **KEYS
    )
    env2 = Env2()
    assert env2.reset(task="h1") is None
    assert env2.dropped == Dropped("transport_error")

    # 3. TRL (RequestsTransport): MissingSchema/SSLError raises TrainerError
    for fatal_exc in (
        requests.exceptions.MissingSchema("no scheme"),
        requests.exceptions.SSLError("bad cert"),
    ):
        sync_t3 = RequestsTransport()
        sync_t3._session = type(
            "S",
            (),
            {
                "request": lambda self, *a, exc=fatal_exc, **k: (_ for _ in ()).throw(
                    exc
                ),
                "close": lambda self: None,
            },
        )()  # type: ignore[assignment]
        Env3 = trl.environment_factory(
            ENV, tools=[], transport=sync_t3, keepalive_seconds=None, **KEYS
        )
        with pytest.raises(TrainerError):
            Env3().reset(task="h1")

    # 4. Tinker (HttpxAsyncTransport): 503 rl_admissions_closed raises, 502 drops transport_error
    class _AsyncStreamResponse:
        def __init__(self, status_code: int, text: str) -> None:
            self.status_code = status_code
            self.text = text
            self.headers: dict[str, str] = {}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def aread(self) -> bytes:
            return self.text.encode()

        async def aiter_lines(self):
            if False:
                yield ""

    async def check_tinker() -> None:
        client_503 = type(
            "C",
            (),
            {
                "stream": lambda self, *a, **k: _AsyncStreamResponse(
                    503, '{"error": "rl_admissions_closed", "message": "closed"}'
                ),
                "aclose": lambda self: asyncio.sleep(0),
            },
        )()
        client_502 = type(
            "C",
            (),
            {
                "stream": lambda self, *a, **k: _AsyncStreamResponse(
                    502, "bad gateway"
                ),
                "aclose": lambda self: asyncio.sleep(0),
            },
        )()
        client_proto = type(
            "C",
            (),
            {
                "stream": lambda self, *a, **k: (_ for _ in ()).throw(
                    httpx.UnsupportedProtocol("bad proto")
                ),
                "aclose": lambda self: asyncio.sleep(0),
            },
        )()

        with pytest.raises(TrainerError) as t_closed:
            env_503 = tinker.FutureAgiMessageEnv(
                ENV,
                _Renderer(),
                {"task": "h1"},
                gate=SessionGate(4),
                sdk_options={
                    "transport": HttpxAsyncTransport(client=client_503),  # type: ignore[arg-type]
                    "keepalive_seconds": None,
                    **KEYS,
                },
            )
            await env_503.initial_observation()
        assert t_closed.value.code == "rl_admissions_closed"

        env_502 = tinker.FutureAgiMessageEnv(
            ENV,
            _Renderer(),
            {"task": "h1"},
            gate=SessionGate(4),
            sdk_options={
                "transport": HttpxAsyncTransport(client=client_502),  # type: ignore[arg-type]
                "keepalive_seconds": None,
                **KEYS,
            },
        )
        await env_502.initial_observation()
        assert env_502.dropped == Dropped("transport_error")

        with pytest.raises(TrainerError):
            env_proto = tinker.FutureAgiMessageEnv(
                ENV,
                _Renderer(),
                {"task": "h1"},
                gate=SessionGate(4),
                sdk_options={
                    "transport": HttpxAsyncTransport(client=client_proto),  # type: ignore[arg-type]
                    "keepalive_seconds": None,
                    **KEYS,
                },
            )
            await env_proto.initial_observation()

    asyncio.run(check_tinker())


def test_breaker_default_threshold_survives_concurrent_blip_and_trips_with_cause() -> (
    None
):
    """R6-B2 & R6-S1: default breaker threshold exceeds concurrency (12), survives one blip, and names last cause."""
    import httpx

    gate = SessionGate(12)
    assert gate.max_consecutive_drops == 36
    # A full batch of 12 concurrent ReadTimeouts must NOT trip the breaker.
    for i in range(12):
        assert classify(httpx.ReadTimeout(f"timeout-{i}"), gate=gate) == Dropped(
            "transport_error"
        )
    gate.record_success()

    # Sustained outage (36 consecutive drops) trips the breaker and includes the last cause.
    for i in range(35):
        classify(httpx.ReadTimeout(f"outage-{i}"), gate=gate)
    with pytest.raises(TrainerError) as tripped:
        classify(httpx.ReadTimeout("upstream timed out on /call"), gate=gate)
    assert tripped.value.code == CONSECUTIVE_DROPS_CODE
    assert "upstream timed out on /call" in str(tripped.value)


def test_connect_errors_raise_until_first_success_then_drop() -> None:
    """R6-S1: wrong host / refused port raises TrainerError at startup; after one success, transient connects drop."""
    import ssl
    import httpx

    gate = SessionGate(4)
    with pytest.raises(TrainerError, match="could not connect"):
        classify(httpx.ConnectError("Name or service not known"), gate=gate)

    gate.record_success()
    assert classify(httpx.ConnectError("temporary reset"), gate=gate) == Dropped(
        "transport_error"
    )

    tls_err = httpx.ConnectError("TLS failed")
    tls_err.__cause__ = ssl.SSLCertVerificationError("self-signed cert")
    with pytest.raises(httpx.ConnectError):
        classify(tls_err, gate=gate)


def test_trl_call_does_not_swallow_keyboard_interrupt() -> None:
    """R6-S3: KeyboardInterrupt during _lost() must propagate, not be deferred to get_reward()."""
    from fi.alk.trainer_adapters import trl

    svc = Service(reward=1.0)
    Env = trl.environment_factory(
        ENV,
        tools=[
            {
                "name": "refund",
                "description": "refund",
                "input_schema": {"type": "object", "properties": {}},
            }
        ],
        transport=svc,
        keepalive_seconds=None,
        **KEYS,
    )
    env = Env()
    assert env.reset(task="h1") is not None
    env._episode._call = lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("boom"))  # type: ignore[method-assign]
    env._lost = lambda _err: (_ for _ in ()).throw(KeyboardInterrupt())  # type: ignore[method-assign]
    with pytest.raises(KeyboardInterrupt):
        env._call("refund", {})
    env._close()


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("<think>plan</think>Hello!", "Hello!"),
        ("<thought>plan</thought>Hello!", "Hello!"),
        ("<reasoning>step 1</reasoning>\nHello!", "Hello!"),
        ("<scratchpad>notes</scratchpad>Hello!", "Hello!"),
        ("<reflection>check</reflection>Hello!", "Hello!"),
        ("prefix</thought>Hello!", "Hello!"),
        ("Hello!<function_call>{}</function_call>", "Hello!"),
        ("<invoke name='say'>hi</invoke>", ""),
        ("<reasoning>only thinking", ""),
    ],
)
def test_clean_speech_text_strips_additional_reasoning_and_tool_markup(
    raw: str, expected: str
) -> None:
    """R6-S4: clean_speech_text strips common reasoning and tool-call XML blocks."""
    from fi.alk.trainer_adapters._core import clean_speech_text

    assert clean_speech_text(raw) == expected


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (500, "<html><body>500 Internal Server Error</body></html>"),
        (500, {"detail": "server error"}),
        (500, {"error": "", "message": "empty code"}),
        (500, {"error": "server_error", "message": "transient"}),
    ],
)
def test_uncoded_and_server_error_500_drop_and_trip_breaker(
    status: int, body: Any
) -> None:
    """R8-B1: uncoded/HTML/server_error 500 drops as transport_error and counts toward the SessionGate breaker."""
    from fi.alk.trainer import Episode

    gate = SessionGate(1, max_consecutive_drops=3)
    for _ in range(2):
        with pytest.raises(TrainerError) as exc_info:
            Episode._raise_for(status, body)
        assert classify(exc_info.value, gate=gate) == Dropped("transport_error")

    with pytest.raises(TrainerError) as exc_info:
        Episode._raise_for(status, body)
    with pytest.raises(TrainerError) as tripped:
        classify(exc_info.value, gate=gate)
    assert tripped.value.code == CONSECUTIVE_DROPS_CODE


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (500, {"error": "internal_bug", "message": "bug", "retryable": False}),
        (501, "not implemented"),
        (501, {"error": "server_error", "message": "not implemented"}),
    ],
)
def test_coded_500_and_501_remain_fatal(status: int, body: Any) -> None:
    """R8-B1: coded non-retryable 500 and 501 raise TrainerError fatally rather than dropping."""
    from fi.alk.trainer import Episode, drop_reason

    gate = SessionGate(1, max_consecutive_drops=3)
    with pytest.raises(TrainerError) as exc_info:
        Episode._raise_for(status, body)
    assert drop_reason(exc_info.value) is None
    with pytest.raises(TrainerError) as raised:
        classify(exc_info.value, gate=gate)
    assert raised.value is exc_info.value


def test_verl_and_tinker_raise_harness_too_old_when_speech_tool_missing(
    verl, tinker
) -> None:
    """R8-S1: missing speech_tool key in task_tools listing raises TrainerError instead of silent non-conversational."""
    svc = Service(reward=0.5)
    orig_req = svc.request

    def without_speech_key(method, url, **kwargs):
        status, body = orig_req(method, url, **kwargs)
        if "/task_tools" in url and isinstance(body, dict):
            body.pop("speech_tool", None)
        return status, body

    svc.request = without_speech_key  # type: ignore[method-assign]
    asvc = AsyncService(svc)

    # 1. veRL
    prev_sdk_options = verl.FutureAgiAgentLoop.sdk_options
    verl.FutureAgiAgentLoop.sdk_options = {
        "transport": asvc,
        "keepalive_seconds": None,
        **KEYS,
    }
    try:
        loop = verl.FutureAgiAgentLoop(
            config=SimpleNamespace(algorithm=SimpleNamespace(adv_estimator="fi_grpo")),
            rollout_config=SimpleNamespace(
                response_length=64, multi_turn=SimpleNamespace(format="hermes")
            ),
            tokenizer=SimpleNamespace(eos_token_id=0),
            server_manager=SimpleNamespace(),
            turn_separator=[],
            apply_chat_template=lambda *a, **kw: None,
        )
        with pytest.raises(
            TrainerError, match="harness too old, update the environment template"
        ):
            asyncio.run(
                loop.run({}, extra_info={"fi_environment": ENV, "fi_task": "h1"})
            )
    finally:
        verl.FutureAgiAgentLoop.sdk_options = prev_sdk_options

    # 2. Tinker
    env = tinker.FutureAgiMessageEnv(
        ENV,
        _Renderer(),
        {"task": "h1"},
        gate=SessionGate(4),
        sdk_options={"transport": asvc, "keepalive_seconds": None, **KEYS},
    )
    with pytest.raises(
        TrainerError, match="harness too old, update the environment template"
    ):
        asyncio.run(env.initial_observation())


@pytest.mark.parametrize("speech_tool", [None, "say"])
def test_tinker_succeeds_against_real_ors_adapter_tools_response(
    tinker, speech_tool: str | None
) -> None:
    """R9-B1: Tinker reads speech_tool from format=openai against real ors_adapter.tools_response (ors has no speech_tool)."""
    from urllib.parse import parse_qs, urlparse

    from fi.alk.harness.ors_adapter import PublicTool, tools_response

    tools = [
        PublicTool(
            "refund",
            "Refund an order.",
            {"type": "object", "properties": {"order_id": {"type": "string"}}},
        ),
        PublicTool("finish", "End.", {"type": "object", "properties": {}}),
    ]
    assert "speech_tool" not in tools_response(tools, "ors", speech_tool=speech_tool)
    assert "speech_tool" in tools_response(tools, "openai", speech_tool=speech_tool)

    svc = Service(reward=1.0)
    orig_req = svc.request

    def real_ors_task_tools(method, url, **kwargs):
        if "/task_tools" in url:
            qs = parse_qs(urlparse(url).query)
            fmt = qs["format"][0] if "format" in qs else None
            return 200, tools_response(tools, fmt, speech_tool=speech_tool)
        return orig_req(method, url, **kwargs)

    svc.request = real_ors_task_tools  # type: ignore[method-assign]
    env = tinker.FutureAgiMessageEnv(
        ENV,
        _Renderer(),
        {"task": "h1"},
        gate=SessionGate(4),
        sdk_options={"transport": AsyncService(svc), "keepalive_seconds": None, **KEYS},
    )
    history = asyncio.run(env.initial_observation())
    assert history
    assert env._speech_tool == speech_tool
    asyncio.run(env.close())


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
            "input_schema": {"type": "object", "properties": {"order_id": {"type": "string"}}},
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
        assert json.loads(env._call("refund", {"order_id": "ORD-1"})) == {"refunded": True}
    rewards = [env.get_reward() for env in envs]
    elapsed = time.monotonic() - started

    assert rewards == [1.0] * 12
    assert Env.gate.active == 0
    assert elapsed < 1.5, f"expected concurrent ~0.4-0.6s, took {elapsed:.2f}s (sequential >= 4.8s)"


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
    assert elapsed < 0.8, f"expected concurrent get_reward ~0.2-0.3s, took {elapsed:.2f}s (sequential >= 1.6s)"


def test_trl_prefetch_past_cap_enforces_limit_and_close_round_cleans_up() -> None:
    from fi.alk.trainer import TrainerError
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


def test_trl_default_grpo_trainer_runs_all_three_phases_concurrently(monkeypatch) -> None:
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
            "input_schema": {"type": "object", "properties": {"order_id": {"type": "string"}}},
        },
        {"name": TERMINAL, "description": "End.", "input_schema": {}},
    ]
    Env = environment_factory(
        ENV, tools=tools, transport=svc, keepalive_seconds=None, **KEYS
    )
    trainer = GRPOTrainer(model="fake", environment_factory=Env)
    batch = [{"prompt": [{"role": "user", "content": ""}], "task": f"h{i % 3}"} for i in range(12)]

    started = time.monotonic()
    result = trainer._generate_and_score_completions(batch)
    elapsed = time.monotonic() - started

    assert result["calculated_rewards"] == [1.0] * 12
    assert result["completion_ids"] == [[10, 11, 20, 21, 22, 12, 99]] * 12
    assert result["env_mask"] == [[1, 1, 0, 0, 0, 1, 1]] * 12
    assert result["logprobs"] == [[-0.1, -0.2, 0.0, 0.0, 0.0, -0.3, -0.4]] * 12
    assert Env.gate.peak == 12
    assert Env.gate.active == 0
    assert elapsed < 1.8, (
        f"expected 3-phase concurrent ~0.6-0.9s, took {elapsed:.2f}s (sequential >= 7.2s)"
    )


def test_trl_rollout_func_handles_drops_and_fatal_cleanup() -> None:
    from fi.alk.trainer_adapters.trl import environment_factory, make_rollout_func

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
            return [[10, 99] for _ in prompt_ids], [[-0.1, -0.2] for _ in prompt_ids], None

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
    Env = environment_factory(ENV, tools=[], transport=svc, keepalive_seconds=None, **KEYS)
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


def test_trl_rollout_func_routes_plain_text_to_speech_tool_and_continues() -> None:
    """Plain-text reply mid-episode is sent to speech_tool (``say``) and continues until customer_done/end."""
    from fi.alk.trainer_adapters.trl import environment_factory, make_rollout_func
    from trainer_fakes import ok

    class _SpeechService(Service):
        def __init__(self) -> None:
            super().__init__(reward=1.0)
            self.say_messages: list[str] = []

        def request(self, method, url, *, headers, json_body=None):
            status, body = super().request(method, url, headers=headers, json_body=json_body)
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

        def _generate_single_turn(self, prompt_ids, _images, _mm, num_generations=1):
            assert num_generations == 1
            self.turn += 1
            self.batch_sizes.append(len(prompt_ids))
            if self.turn == 1:
                # Plain-text reply mid-episode (no tool_calls)
                return [[10] for _ in prompt_ids], [[-0.1] for _ in prompt_ids], None
            if self.turn == 2:
                # Tool call after receiving customer's response from say()
                return [[11] for _ in prompt_ids], [[-0.2] for _ in prompt_ids], None
            # Second plain-text reply that triggers customer_done (finished=True)
            return [[13] for _ in prompt_ids], [[-0.3] for _ in prompt_ids], None

        def _parse_response(self, _tokenizer, ids, **_kwargs):
            if ids == [10]:
                return {"role": "assistant", "content": "Could you share your order number?", "tool_calls": []}
            if ids == [11]:
                return {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "type": "function",
                            "function": {"name": "refund", "arguments": {"order_id": "ORD-1"}},
                        }
                    ],
                }
            if ids == [13]:
                return {"role": "assistant", "content": "All set, refunded!", "tool_calls": []}
            return {"role": "assistant", "content": "", "tool_calls": []}

        def _get_tool_suffix_ids(self, _tool_messages):
            return [20, 21]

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
    assert out["rewards"] == [1.0, 1.0]
    assert out["completion_ids"] == [[10, 20, 21, 11, 20, 21, 13, 20, 21]] * 2
    assert out["env_mask"] == [[1, 0, 0, 1, 0, 0, 1, 0, 0]] * 2
    assert Env.gate.active == 0

    # Reasoning-only / empty plain text ends the rollout without calling say().
    svc2 = _SpeechService()
    Env2 = environment_factory(ENV, transport=svc2, keepalive_seconds=None, **KEYS)

    class _EmptySpeechTrainer(_FakeTrainer):
        def _generate_single_turn(self, prompt_ids, _images, _mm, num_generations=1):
            self.turn += 1
            return [[12] for _ in prompt_ids], [[-0.1] for _ in prompt_ids], None

        def _parse_response(self, _tokenizer, ids, **_kwargs):
            return {"role": "assistant", "content": "<think>reasoning only</think>", "tool_calls": []}

    trainer2 = _EmptySpeechTrainer()
    out2 = make_rollout_func(Env2)([r["prompt"] for r in _FakeTrainer._alk_batch_inputs], trainer2)
    assert trainer2.turn == 1
    assert svc2.say_messages == []
    assert out2["rewards"] == [1.0, 1.0]
    assert Env2.gate.active == 0


def test_trl_default_max_tool_calling_iterations_is_40_and_warns_on_length_clip() -> None:
    from fi.alk.trainer_adapters.trl import (
        DEFAULT_MAX_TOOL_CALLING_ITERATIONS,
        environment_factory,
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
        _alk_batch_inputs = [{"prompt": [{"role": "user", "content": ""}], "task": "h0"}]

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
                            "function": {"name": "refund", "arguments": {"order_id": "1"}},
                        }
                    ],
                }
            return {"role": "assistant", "content": "", "tool_calls": []}

        def _get_tool_suffix_ids(self, _msgs):
            return [20]

    svc = _LongLoopService()
    Env = environment_factory(ENV, transport=svc, keepalive_seconds=None, **KEYS)
    trainer = _LoopTrainer(target_turns=22)
    out = make_rollout_func(Env)([_LoopTrainer._alk_batch_inputs[0]["prompt"]], trainer)
    assert svc.tool_calls == 22
    assert out["rewards"] == [1.0]

    # When max_completion_length clips an episode, a warning is emitted.
    svc_clip = _LongLoopService()
    Env_clip = environment_factory(ENV, transport=svc_clip, keepalive_seconds=None, **KEYS)
    trainer_clip = _LoopTrainer(target_turns=10)
    trainer_clip.max_completion_length = 4
    with pytest.warns(UserWarning, match="max_completion_length"):
        make_rollout_func(Env_clip)(
            [_LoopTrainer._alk_batch_inputs[0]["prompt"]], trainer_clip
        )


def test_trl_weight_sync_callback_proves_update_and_catches_stale_vllm(monkeypatch) -> None:
    from types import SimpleNamespace

    from fi.alk.trainer_adapters.trl import (
        DEFAULT_VLLM_GPU_MEMORY_UTILIZATION,
        WeightSyncCallback,
    )

    assert DEFAULT_VLLM_GPU_MEMORY_UTILIZATION == 0.8

    responses: list[dict[str, Any]] = [
        # on_train_begin: greedy + lp1 + lp2
        {"choices": [{"text": "base reply"}]},
        {"choices": [{"logprobs": {"token_logprobs": [-1.0, -2.0]}}]},
        {"choices": [{"logprobs": {"token_logprobs": [-1.0, -2.0001]}}]},
        # step 2 after grad_norm > 0: weights changed
        {"choices": [{"text": "updated reply"}]},
        {"choices": [{"logprobs": {"token_logprobs": [-0.8, -1.5]}}]},
        # step 3 after grad_norm > 0: unchanged 1
        {"choices": [{"text": "updated reply"}]},
        {"choices": [{"logprobs": {"token_logprobs": [-0.8, -1.5]}}]},
        # step 4 after grad_norm > 0: unchanged 2 -> raises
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
    cb.on_log(None, SimpleNamespace(global_step=2), control, logs={"reward": 0.5, "grad_norm": 0.3})
    assert cb.verified_updates == 1
    assert cb.unchanged_streak == 0

    cb.on_log(None, SimpleNamespace(global_step=3), control, logs={"reward": 0.5, "grad_norm": 0.2})
    assert cb.unchanged_streak == 1
    with pytest.raises(RuntimeError, match="weight sync failed"):
        cb.on_log(None, SimpleNamespace(global_step=4), control, logs={"reward": 0.5})

    # GRPOTrainer warns when vllm_gpu_memory_utilization > 0.85.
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


def test_trl_zero_std_stop_callback_stops_after_consecutive_rounds(monkeypatch) -> None:
    from types import SimpleNamespace

    from fi.alk.trainer_adapters.trl import ZeroStdStopCallback

    events: list[dict[str, Any]] = []
    cb = ZeroStdStopCallback(consecutive_rounds=3, threshold=0.9, on_stop=events.append)
    control = SimpleNamespace(should_training_stop=False)

    cb.on_log(None, SimpleNamespace(global_step=1), control, logs={"frac_reward_zero_std": 1.0})
    cb.on_log(None, SimpleNamespace(global_step=2), control, logs={"frac_reward_zero_std": 0.95})
    assert cb.streak == 2
    assert control.should_training_stop is False

    # Dropping below threshold resets streak.
    cb.on_log(None, SimpleNamespace(global_step=3), control, logs={"frac_reward_zero_std": 0.5})
    assert cb.streak == 0

    cb.on_log(None, SimpleNamespace(global_step=4), control, logs={"frac_reward_zero_std": 0.9})
    cb.on_log(None, SimpleNamespace(global_step=5), control, logs={"frac_reward_zero_std": 1.0})
    assert control.should_training_stop is False
    cb.on_log(None, SimpleNamespace(global_step=6), control, logs={"frac_reward_zero_std": 1.0})
    assert control.should_training_stop is True
    assert cb.stopped_at_step == 6
    assert len(events) == 1

    # GRPOTrainer attaches ZeroStdStopCallback by default when BaseGRPOTrainer accepts callbacks.
    class _FakeBaseWithCallbacks:
        def __init__(self, *, callbacks=None, **_kw: Any) -> None:
            self.callbacks = list(callbacks or [])

    _install(monkeypatch, "trl", GRPOTrainer=_FakeBaseWithCallbacks)
    from fi.alk.trainer_adapters.trl import GRPOTrainer

    trainer = GRPOTrainer(model="m")
    assert any(isinstance(c, ZeroStdStopCallback) for c in trainer.callbacks)


def test_trl_eval_server_session_keeps_server_alive_until_eval_done() -> None:
    from fi.alk.trainer_adapters.trl import EvalServerSession, wait_for_evaluation

    events: list[str] = []
    polls = iter(
        [
            {"evaluation_id": "ev-1", "state": "pending"},
            {"evaluation_id": "ev-1", "state": "running"},
            {"evaluation_id": "ev-1", "state": "completed", "pass_rate": 0.08, "ungraded_by": {}},
        ]
    )

    class _FakeResp:
        def __init__(self, payload: dict[str, Any]) -> None:
            self._payload = payload

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, Any]:
            return self._payload

    def fake_get(_url: str, **_kw: Any) -> _FakeResp:
        payload = next(polls)
        events.append(f"poll:{payload['state']}")
        return _FakeResp(payload)

    def stop_server() -> None:
        events.append("stop_server")

    with EvalServerSession(stop_server) as session:
        session.register(
            lambda: wait_for_evaluation(
                "https://api.example.com/rl",
                "ev-1",
                poll_interval=0.0,
                http_get=fake_get,
                sleep_fn=lambda _s: None,
            )
        )
        assert "stop_server" not in events

    assert events == ["poll:pending", "poll:running", "poll:completed", "stop_server"]
    assert session.results[0]["pass_rate"] == 0.08


def test_trl_run_nograd_parity_check_matches_baseline_and_checks_length() -> None:
    import threading

    from fi.alk.trainer_adapters.trl import (
        environment_factory,
        run_nograd_parity_check,
    )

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
            return [[10, 99] for _ in prompt_ids], [[-0.1, -0.2] for _ in prompt_ids], None

        def _parse_response(self, _tok, _ids, **_kw):
            return {"role": "assistant", "content": "", "tool_calls": []}

    class _ParityService(Service):
        def __init__(self) -> None:
            super().__init__(reward=0.0)
            self._finish_idx = 0
            self._lock = threading.Lock()

        def stream(self, method, url, *, headers, json_body=None):
            if json_body and json_body.get("name") == TERMINAL:
                with self._lock:
                    self._finish_idx += 1
                    # 3 of 30 pass -> 10.0% (close to 7.9% baseline)
                    self.reward = 1.0 if self._finish_idx in (1, 15, 29) else 0.0
                    yield from super().stream(method, url, headers=headers, json_body=json_body)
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
    dataset = [{"prompt": [{"role": "user", "content": ""}], "task": f"t-{i}"} for i in range(35)]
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


def test_trl_futureagi_labels_callback_updates_round_and_checkpoint() -> None:
    from types import SimpleNamespace

    from fi.alk.trainer_adapters.trl import FutureAGILabels, environment_factory

    class _HeaderService(Service):
        def __init__(self) -> None:
            super().__init__()
            self.stream_headers: list[tuple[str, dict[str, str]]] = []

        def stream(self, method: str, url: str, *, headers: Mapping[str, str], json_body: Any = None):
            self.stream_headers.append((url, dict(headers)))
            return super().stream(method, url, headers=headers, json_body=json_body)

    svc = _HeaderService()
    Env = environment_factory(
        ENV,
        training_run="qwen-grpo-dec10",
        transport=svc,
        keepalive_seconds=None,
        **KEYS,
    )
    cb = FutureAGILabels("qwen-grpo-dec10", checkpoint_prefix="ckpt", environment=Env)
    cb.on_step_begin(None, SimpleNamespace(global_step=5), None)
    cb.on_save(None, SimpleNamespace(global_step=5), None)

    env = Env()
    env.reset(task="h1")
    env.get_reward()

    cb.on_step_begin(None, SimpleNamespace(global_step=6), None)
    Env.prefetch(["h2"])
    env2 = Env()
    env2.reset(task="h2")
    env2.get_reward()
    Env.close_round()

    # Skip the tool-probe session; check the two rollout episodes.
    rollout_headers = [hdrs for url, hdrs in svc.stream_headers if url.endswith("/create_session")][-2:]
    assert rollout_headers[0]["X-FI-Training-Run"] == "qwen-grpo-dec10"
    assert rollout_headers[0]["X-FI-Round"] == "5"
    assert rollout_headers[0]["X-FI-Checkpoint"] == "ckpt-5"
    assert rollout_headers[1]["X-FI-Training-Run"] == "qwen-grpo-dec10"
    assert rollout_headers[1]["X-FI-Round"] == "6"
    assert rollout_headers[1]["X-FI-Checkpoint"] == "ckpt-5"


def test_trl_futureagi_labels_binds_mapping_and_keeps_identity() -> None:
    from types import SimpleNamespace

    from fi.alk.trainer_adapters.trl import FutureAGILabels, environment_factory

    svc = Service()
    env_a = environment_factory(ENV, transport=svc, keepalive_seconds=None, **KEYS)
    env_b = environment_factory(
        ENV,
        training_run="run-1",
        transport=svc,
        keepalive_seconds=None,
        **KEYS,
    )
    env_other = environment_factory(
        ENV,
        training_run="run-1",
        transport=svc,
        keepalive_seconds=None,
        **KEYS,
    )

    cb = FutureAGILabels("run-1", checkpoint_prefix="ckpt")
    cb.bind({"a": env_a, "b": env_b})
    cb.on_step_begin(None, SimpleNamespace(global_step=3), None)
    cb.on_save(None, SimpleNamespace(global_step=3), None)

    assert env_a._label_state.as_kwargs() == {
        "training_run": "run-1",
        "round": 3,
        "checkpoint": "ckpt-3",
    }
    assert env_b._label_state.as_kwargs() == {
        "training_run": "run-1",
        "round": 3,
        "checkpoint": "ckpt-3",
    }
    # Separate unbound env with the same training_run must not be cross-wired.
    assert env_other._label_state.as_kwargs() == {"training_run": "run-1"}


def test_trl_trainer_kwargs_and_stock_trainer_fail_closed() -> None:
    from types import SimpleNamespace

    from fi.alk.trainer import TrainerError
    from fi.alk.trainer_adapters.trl import environment_factory, make_rollout_func

    Env = environment_factory(ENV, transport=Service(), keepalive_seconds=None, **KEYS)
    with pytest.raises(TrainerError, match="GRPOTrainer"):
        Env.trainer_kwargs()

    rollout = make_rollout_func(Env)
    stock_trainer = SimpleNamespace()
    with pytest.raises(TrainerError, match="_alk_batch_inputs"):
        rollout([[{"role": "user", "content": ""}]], stock_trainer)


def test_trl_rollout_func_drops_failed_generation_per_task_and_grades_rest() -> None:
    from fi.alk.trainer_adapters.trl import environment_factory, make_rollout_func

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
                raise RuntimeError("500 Internal Server Error: Failed to parse tool call arguments as JSON")
            seq = prompt_ids[0]
            if 501 in seq:
                raise RuntimeError("500 Internal Server Error: Failed to parse tool call arguments as JSON")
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
            self._turn_by_sig[tid] = {"role": "assistant", "content": "", "tool_calls": []}
            return [[tid, 99]], [[-0.1, -0.2]], None

        def _parse_response(self, _tok, ids, **_kw):
            return self._turn_by_sig.get(ids[0], {"role": "assistant", "content": "", "tool_calls": []})

        def _get_tool_suffix_ids(self, msgs):
            if any(m.get("name") == "say" for m in msgs):
                return [501]
            return [500]

    svc = Service(reward=1.0)
    tools = [
        {
            "name": "say",
            "description": "Speak to user",
            "input_schema": {"type": "object", "properties": {"message": {"type": "string"}}, "required": ["message"]},
        },
        {"name": TERMINAL, "description": "End", "input_schema": {"type": "object"}},
    ]
    Env = environment_factory(ENV, tools=tools, transport=svc, keepalive_seconds=None, **KEYS)
    rollout = make_rollout_func(Env)
    trainer = _FlakyGenTrainer()
    with pytest.warns(UserWarning, match="rollout 0 dropped on generation error"):
        out = rollout([r["prompt"] for r in trainer._alk_batch_inputs], trainer)
    assert out["rewards"] == [None, 1.0, 1.0]
    assert Env.gate.active == 0


def test_trl_rollout_func_terminal_method_and_non_identifier_tool_name_end_to_end() -> None:
    from fi.alk.trainer_adapters.trl import environment_factory, make_rollout_func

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
            return [[self._step, 99] for _ in prompt_ids], [[-0.1, -0.2] for _ in prompt_ids], None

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
                        {"type": "function", "function": {"name": TERMINAL, "arguments": {}}}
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
    Env = environment_factory(ENV, tools=tools, transport=svc, keepalive_seconds=None, **KEYS)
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
    from fi.alk.trainer_adapters.trl import environment_factory, make_rollout_func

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
    Env = environment_factory(ENV, tools=[], transport=svc, keepalive_seconds=None, **KEYS)
    rollout = make_rollout_func(Env)
    with pytest.raises(ConnectionError, match="vLLM server unreachable"):
        rollout([r["prompt"] for r in _DownTrainer._alk_batch_inputs], _DownTrainer())
    assert Env.gate.active == 0
