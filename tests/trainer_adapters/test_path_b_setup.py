"""What a Path B user sets up around the rollout: the dataset, the run labels, and a proxy on a known port."""

from __future__ import annotations

import socket
import sys
import types
from typing import Any

import pytest

from fi.alk.trainer_adapters import trl as trl_adapter
from fi.alk.trainer_adapters.policy_capture import PolicyCaptureProxy
from fi.alk.trainer_adapters.trl import FutureAGILabels, path_b_rollout_func, path_b_train_dataset

EPISODE = {
    "episode_id": "ep-1",
    "attempt_number": 1,
    "task_spec": "t1",
    "reward": 1.0,
    "grading": {"graded": True},
    "model_calls": [{"prompt_token_ids": [1, 2], "completion_token_ids": [3], "logprobs": [-0.1]}],
}


def _rollout(started: list[dict[str, Any]], **kwargs: Any) -> Any:
    def start(environment: str, **sent: Any) -> dict[str, str]:
        started.append(sent)
        return {"run_id": f"run-{len(started)}"}

    return path_b_rollout_func(
        "retail@retail_base",
        policy_base_url="https://tunnel.example",
        policy_api_key="k",
        poll_interval=0.0,
        sleep_fn=lambda _s: None,
        start_run_fn=start,
        run_episodes_fn=lambda run_id: {"run_id": run_id, "state": "completed", "episodes": [EPISODE]},
        **kwargs,
    )


class _Trainer:
    def __init__(self, step: int) -> None:
        self.state = types.SimpleNamespace(global_step=step)


def test_path_b_dataset_rows_carry_the_task_handle_as_the_prompt(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = types.ModuleType("datasets")
    fake.Dataset = types.SimpleNamespace(from_list=lambda rows: rows)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "datasets", fake)
    asked: list[tuple[str, dict[str, Any]]] = []

    def tasks(environment: str, **options: Any) -> list[str]:
        asked.append((environment, options))
        return ["t1", "t2"]

    monkeypatch.setattr(trl_adapter.sdk, "tasks", tasks)
    rows = path_b_train_dataset("retail@retail_base", base_url="https://rl.example/v1")
    assert rows == [{"prompt": "t1", "task": "t1"}, {"prompt": "t2", "task": "t2"}]
    assert asked == [("retail@retail_base", {"base_url": "https://rl.example/v1"})]

    started: list[dict[str, Any]] = []
    _rollout(started)([row["prompt"] for row in rows])
    assert started[0]["tasks"] == ["t1", "t2"]


@pytest.mark.parametrize("interval", [0, 0.0, -1, "2", True])
def test_a_rollout_with_the_real_sleep_refuses_a_poll_interval_that_would_spin_before_any_run(interval: Any) -> None:
    started: list[dict[str, Any]] = []
    with pytest.raises(ValueError, match="poll_interval"):
        path_b_rollout_func(
            "retail@retail_base",
            policy_base_url="https://tunnel.example",
            policy_api_key="k",
            poll_interval=interval,
            start_run_fn=lambda environment, **sent: started.append(sent) or {"run_id": "r1"},
        )
    assert started == []


def test_a_caller_supplied_sleep_may_poll_without_pause() -> None:
    started: list[dict[str, Any]] = []
    rollout = _rollout(started)
    rollout(["t1"])
    assert len(started) == 1


def test_an_unlabelled_rollout_sends_no_label() -> None:
    started: list[dict[str, Any]] = []
    _rollout(started)(["t1"], trainer=_Trainer(7))
    assert set(started[0]) == {"policy", "tasks", "trials"}


def test_a_training_run_labels_every_step_with_the_trainers_step_as_its_round() -> None:
    started: list[dict[str, Any]] = []
    rollout = _rollout(started, training_run="  qwen-grpo  ")
    rollout(["t1"], trainer=_Trainer(0))
    rollout(["t1"], trainer=_Trainer(1))
    assert [(s["training_run"], s["round"]) for s in started] == [("qwen-grpo", 0), ("qwen-grpo", 1)]
    assert "checkpoint" not in started[0]


def test_without_a_trainer_the_round_counts_the_runs_started() -> None:
    started: list[dict[str, Any]] = []
    rollout = _rollout(started, training_run="run-a", checkpoint="base")
    rollout(["t1"])
    rollout(["t1"])
    rollout.set_labels(round=9, checkpoint="step-9")
    rollout(["t1"])
    assert [(s["round"], s["checkpoint"]) for s in started] == [(0, "base"), (1, "base"), (9, "step-9")]


@pytest.mark.parametrize("bad", ["", "   ", "x" * 129, "bad\nrun"])
def test_a_training_run_label_the_service_would_refuse_is_refused_here(bad: str) -> None:
    with pytest.raises(ValueError):
        _rollout([], training_run=bad)


def test_the_labels_callback_sets_round_and_checkpoint_on_a_path_b_rollout() -> None:
    started: list[dict[str, Any]] = []
    rollout = _rollout(started)
    labels = FutureAGILabels("run-a", environment=rollout)
    labels.on_step_begin(None, types.SimpleNamespace(global_step=3), None)
    rollout(["t1"])
    labels.on_save(None, types.SimpleNamespace(global_step=3), None)
    labels.on_step_begin(None, types.SimpleNamespace(global_step=4), None)
    rollout(["t1"])
    assert (started[0]["training_run"], started[0]["round"]) == ("run-a", 3)
    assert "checkpoint" not in started[0]
    assert (started[1]["round"], started[1]["checkpoint"]) == (4, "step-3")


def test_labels_reach_the_runs_route_through_the_sdk() -> None:
    sent: list[Any] = []

    class _Transport:
        def request(self, method: str, url: str, *, headers: Any, json_body: Any = None) -> tuple[int, Any]:
            if method == "POST":
                sent.append(json_body)
                return 201, {"run_id": "r1"}
            return 200, {"run_id": "r1", "state": "completed", "episodes": [EPISODE]}

    rollout = path_b_rollout_func(
        "retail@retail_base",
        policy_base_url="https://tunnel.example",
        policy_api_key="k",
        poll_interval=0.0,
        sleep_fn=lambda _s: None,
        training_run="run-a",
        base_url="https://rl.example/v1",
        api_key="k",
        secret_key="s",
        transport=_Transport(),
    )
    rollout(["t1"], trainer=_Trainer(5))
    assert (sent[0]["training_run"], sent[0]["round"]) == ("run-a", 5)


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def test_the_proxy_listens_on_the_port_it_is_given() -> None:
    port = _free_port()
    with PolicyCaptureProxy("http://127.0.0.1:9", port=port) as proxy:
        assert proxy.port == port
        assert proxy.base_url == f"http://127.0.0.1:{port}"


def test_a_port_already_in_use_says_how_to_free_it() -> None:
    with PolicyCaptureProxy("http://127.0.0.1:9") as first:
        with pytest.raises(RuntimeError, match=rf"port {first.port}.*proxy\.close\(\)"):
            PolicyCaptureProxy("http://127.0.0.1:9", port=first.port)


class _FakeBaseTrainer:
    """Stands in for ``trl.GRPOTrainer``: keeps what it was given and plays one batch through ``rollout_func``."""

    def __init__(self, *, rollout_func: Any = None, callbacks: Any = None, **_: Any) -> None:
        self.rollout_func = rollout_func
        self.state = types.SimpleNamespace(global_step=2)

    def _generate_and_score_completions(self, inputs: list[dict[str, Any]]) -> Any:
        return self.rollout_func([row["prompt"] for row in inputs], self)


def _trainer(monkeypatch: pytest.MonkeyPatch, **kwargs: Any) -> Any:
    fake = types.ModuleType("trl")
    fake.GRPOTrainer = _FakeBaseTrainer  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "trl", fake)
    return trl_adapter.GRPOTrainer(**kwargs)


def test_the_trainer_binds_the_labels_callback_to_a_path_b_rollout(monkeypatch: pytest.MonkeyPatch) -> None:
    started: list[dict[str, Any]] = []
    labels = FutureAGILabels("run-a")
    trainer = _trainer(monkeypatch, rollout_func=_rollout(started), callbacks=[labels])
    labels.on_step_begin(None, trainer.state, None)
    trainer._generate_and_score_completions([{"prompt": "t1", "task": "t1"}])
    assert (started[0]["training_run"], started[0]["round"]) == ("run-a", 2)


@pytest.mark.parametrize(
    "bad", [{"training_run": "x" * 200 + "\n"}, {"checkpoint": "bad\nckpt"}, {"round": -1}, {"round": True}]
)
def test_set_labels_refuses_what_the_service_would_refuse_and_keeps_the_old_labels(bad: dict[str, Any]) -> None:
    started: list[dict[str, Any]] = []
    rollout = _rollout(started, training_run="run-a")
    with pytest.raises(ValueError):
        rollout.set_labels(**bad)
    rollout(["t1"])
    assert (started[0]["training_run"], started[0]["round"]) == ("run-a", 0)
    assert "checkpoint" not in started[0]


def test_a_run_that_fails_ends_the_wait_and_one_that_never_ends_times_out() -> None:
    def rollout_reading(state: str, **kwargs: Any) -> Any:
        return path_b_rollout_func(
            "retail@retail_base",
            policy_base_url="https://tunnel.example",
            policy_api_key="k",
            poll_interval=0.0,
            sleep_fn=lambda _s: None,
            start_run_fn=lambda *_a, **_kw: {"run_id": "r1"},
            run_episodes_fn=lambda run_id: {"run_id": run_id, "state": state, "episodes": []},
            **kwargs,
        )

    assert rollout_reading("canceled")(["t1"])["rewards"] == [None]
    with pytest.raises(TimeoutError, match="Path B run r1 still 'running'"):
        rollout_reading("running", timeout=0.0)(["t1"])


def test_the_trainer_leaves_a_rollout_that_is_not_ours_untouched(monkeypatch: pytest.MonkeyPatch) -> None:
    def theirs(prompts: list[Any], trainer: Any) -> dict[str, Any]:
        return {"prompt_ids": [], "completion_ids": [], "logprobs": []}

    trainer = _trainer(monkeypatch, rollout_func=theirs)
    assert trainer.rollout_func is theirs
    trainer._generate_and_score_completions([{"prompt": "t1", "task": "t1"}])
    assert trainer.last_rollout is None


def test_the_trainer_keeps_the_last_batch_it_trained_on_with_each_rows_task(monkeypatch: pytest.MonkeyPatch) -> None:
    trainer = _trainer(monkeypatch, rollout_func=_rollout([]))
    assert trainer.last_rollout is None
    returned = trainer._generate_and_score_completions([{"prompt": "t1", "task": "t1"}])
    assert "tasks" not in returned
    assert trainer.last_rollout == {**returned, "tasks": ["t1"]}
    assert trainer.last_rollout["rewards"] == [1.0]


def test_the_proxy_picks_a_free_port_by_default_and_refuses_a_bad_one() -> None:
    with PolicyCaptureProxy("http://127.0.0.1:9") as proxy:
        assert proxy.port > 0
    for bad in (-1, 65536, True, "8080"):
        with pytest.raises(ValueError, match="port"):
            PolicyCaptureProxy("http://127.0.0.1:9", port=bad)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "ended",
    [{"status": "completed"}, {"state": "COMPLETED"}, {"state": "cancelled"}, {"done": True}],
)
def test_a_custom_run_reader_ends_the_wait_on_any_end_shape(ended: dict[str, Any]) -> None:
    started: list[dict[str, Any]] = []

    def start(environment: str, **sent: Any) -> dict[str, str]:
        started.append(sent)
        return {"run_id": "run-1"}

    rollout = path_b_rollout_func(
        "retail@retail_base",
        policy_base_url="https://tunnel.example",
        policy_api_key="k",
        poll_interval=0.0,
        sleep_fn=lambda _s: None,
        timeout=5.0,
        start_run_fn=start,
        run_episodes_fn=lambda run_id: {"run_id": run_id, "episodes": [EPISODE], **ended},
    )
    rollout(["t1"])
    assert len(started) == 1
