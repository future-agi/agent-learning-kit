"""The SDK calls around a training loop, and the ``alk rl`` command over them, against a recording transport.

The rules under test: each call reaches its own route with the trainer's keys, a model key travels only in a
body, a name in a query is escaped, a wait stops on a terminal state, and the CLI never takes a key as an argument.
"""

from __future__ import annotations

import json
from typing import Any, Iterator, Mapping

import pytest
import requests

from fi.alk import rl_cli, trainer
from fi.alk.cli import main as alk_main
from fi.alk.trainer import TrainerError

BASE = "https://rl.example/v1"
KEYS = {"base_url": BASE, "api_key": "k", "secret_key": "s"}


class _Recorder:
    def __init__(self, *answers: tuple[int, Any]) -> None:
        self.answers = list(answers)
        self.sent: list[tuple[str, str, dict[str, str], Any]] = []

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str],
        json_body: Any = None,
    ) -> tuple[int, Any]:
        self.sent.append((method, url, dict(headers), json_body))
        return self.answers.pop(0)

    def stream(self, *args: Any, **kwargs: Any) -> Iterator[tuple[str, str]]:  # pragma: no cover - unused
        raise AssertionError("no stream in these calls")


def _routes(transport: _Recorder) -> list[tuple[str, str]]:
    return [(method, url) for method, url, _, _ in transport.sent]


def test_check_key_names_the_environment_in_an_escaped_query() -> None:
    answer = {"ok": True, "environments": ["Retail / Base"], "environment": {"train_tasks": 70}}
    transport = _Recorder((200, {"ok": True, "environments": []}), (200, answer))
    assert trainer.check_key(transport=transport, **KEYS) == {"ok": True, "environments": []}
    assert trainer.check_key("Retail / Base", transport=transport, **KEYS) == answer
    assert _routes(transport) == [
        ("GET", f"{BASE}/check_key"),
        ("GET", f"{BASE}/check_key?env_name=Retail%20%2F%20Base"),
    ]
    assert transport.sent[0][2]["X-Api-Key"] == "k" and transport.sent[0][2]["X-Secret-Key"] == "s"


def test_a_key_that_cannot_train_raises_with_the_services_code() -> None:
    transport = _Recorder((403, {"error": "rl_not_enabled", "message": "RL is off."}))
    with pytest.raises(TrainerError) as refused:
        trainer.check_key(transport=transport, **KEYS)
    assert refused.value.code == "rl_not_enabled" and refused.value.status == 403


def test_environments_sessions_and_runs_are_listed() -> None:
    transport = _Recorder(
        (200, ["retail", "airline"]),
        (200, {"sessions": [{"session_id": "s1", "reward": 1.0}]}),
        (200, {"runs": [{"run_id": "r1", "state": "running"}]}),
        (200, {"runs": []}),
    )
    assert trainer.environments(transport=transport, **KEYS) == ["retail", "airline"]
    assert trainer.sessions("retail", transport=transport, **KEYS) == [{"session_id": "s1", "reward": 1.0}]
    assert trainer.runs("retail", transport=transport, **KEYS) == [{"run_id": "r1", "state": "running"}]
    assert trainer.runs(transport=transport, **KEYS) == []
    assert _routes(transport) == [
        ("GET", f"{BASE}/list_environments"),
        ("GET", f"{BASE}/sessions?env_name=retail"),
        ("GET", f"{BASE}/runs?env_name=retail"),
        ("GET", f"{BASE}/runs"),
    ]


def test_cancel_run_posts_to_the_runs_own_cancel_route() -> None:
    transport = _Recorder((200, {"run_id": "r1", "state": "canceled", "cancel_reason": "trainer_cancelled"}))
    assert trainer.cancel_run("r1", transport=transport, **KEYS)["state"] == "canceled"
    assert transport.sent[0][:2] == ("POST", f"{BASE}/runs/r1/cancel")
    assert transport.sent[0][3] == {}


def test_start_run_sends_the_model_name_parallelism_and_pins_only_when_given() -> None:
    transport = _Recorder((201, {"run_id": "r1"}), (201, {"run_id": "r2"}))
    policy = {"policy_base_url": "https://gw.example/v1", "policy_api_key": "model-key"}
    trainer.start_run("retail", transport=transport, **policy, **KEYS)
    trainer.start_run(
        "retail",
        policy_model="qwen-step-40",
        parallelism=4,
        release_digest="sha256:abc",
        transport=transport,
        **policy,
        **KEYS,
    )
    plain, full = transport.sent[0][3], transport.sent[1][3]
    assert plain == {"env_name": "retail", "trials": 1, "policy": {"base_url": "https://gw.example/v1", "api_key": "model-key"}}
    assert full["policy"]["model"] == "qwen-step-40"
    assert (full["parallelism"], full["release_digest"]) == (4, "sha256:abc")


def test_run_episodes_filters_ride_on_every_page() -> None:
    transport = _Recorder(
        (200, {"run_id": "r1", "episodes": [{"episode_id": "e0"}], "has_more": True, "next_offset": 1}),
        (200, {"run_id": "r1", "episodes": [{"episode_id": "e1"}], "has_more": False}),
    )
    run = trainer.run_episodes("r1", finished=True, include_tool_calls=True, transport=transport, **KEYS)
    assert [ep["episode_id"] for ep in run["episodes"]] == ["e0", "e1"]
    assert [url for _, url in _routes(transport)] == [
        f"{BASE}/runs/r1/episodes?limit=500&offset=0&finished=true&include_tool_calls=true",
        f"{BASE}/runs/r1/episodes?limit=500&offset=1&finished=true&include_tool_calls=true",
    ]


def test_run_episodes_can_ask_for_only_unfinished_episodes() -> None:
    transport = _Recorder((200, {"run_id": "r1", "episodes": []}))
    trainer.run_episodes("r1", finished=False, transport=transport, **KEYS)
    assert transport.sent[0][1] == f"{BASE}/runs/r1/episodes?limit=500&offset=0&finished=false"


@pytest.mark.parametrize("ending", sorted(trainer.RUN_TERMINAL_STATES))
def test_wait_for_run_polls_until_a_terminal_state_and_returns_the_run(ending: str) -> None:
    transport = _Recorder(
        (200, {"run_id": "r1", "state": "queued", "episodes": []}),
        (200, {"run_id": "r1", "state": "running", "episodes": []}),
        (200, {"run_id": "r1", "state": ending, "episodes": [{"reward": 1.0}]}),
    )
    slept: list[float] = []
    run = trainer.wait_for_run("r1", poll_interval=3.0, transport=transport, sleep_fn=slept.append, **KEYS)
    assert run["state"] == ending and run["episodes"] == [{"reward": 1.0}]
    assert slept == [3.0, 3.0]


@pytest.mark.parametrize("bad", [0, 0.0, -1, "5", True])
def test_wait_for_run_refuses_a_poll_interval_that_would_not_pause(bad: Any) -> None:
    transport = _Recorder()
    with pytest.raises(ValueError, match="poll_interval"):
        trainer.wait_for_run("r1", poll_interval=bad, transport=transport, **KEYS)
    assert transport.sent == []


@pytest.mark.parametrize("bad", [0, 0.0, -1, "5", True])
def test_wait_for_evaluation_refuses_a_poll_interval_that_would_not_pause(bad: Any) -> None:
    transport = _Recorder()
    with pytest.raises(ValueError, match="poll_interval"):
        trainer.wait_for_evaluation("ev1", poll_interval=bad, transport=transport, **KEYS)
    assert transport.sent == []


def test_wait_for_evaluation_reads_through_evaluation_and_raises_on_a_failed_one() -> None:
    transport = _Recorder(
        (200, {"evaluation_id": "ev1", "state": "running"}),
        (200, {"evaluation_id": "ev1", "state": "completed", "pass_rate": 0.5}),
        (200, {"evaluation_id": "ev2", "state": "failed"}),
    )
    done = trainer.wait_for_evaluation("ev1", transport=transport, sleep_fn=lambda _: None, **KEYS)
    assert done["pass_rate"] == 0.5
    with pytest.raises(RuntimeError, match="state='failed'"):
        trainer.wait_for_evaluation("ev2", transport=transport, sleep_fn=lambda _: None, **KEYS)
    assert [url for _, url in _routes(transport)] == [f"{BASE}/evaluations/ev1"] * 2 + [f"{BASE}/evaluations/ev2"]


def test_wait_for_run_times_out_without_cancelling_the_run() -> None:
    transport = _Recorder((200, {"run_id": "r1", "state": "running", "episodes": []}))
    with pytest.raises(TimeoutError, match="still 'running'"):
        trainer.wait_for_run("r1", timeout=0.0, transport=transport, sleep_fn=lambda _: None, **KEYS)
    assert _routes(transport) == [("GET", f"{BASE}/runs/r1/episodes?limit=500&offset=0")]


def test_start_evaluation_sends_the_checkpoint_once_and_keeps_the_model_key_in_the_body() -> None:
    transport = _Recorder((202, {"evaluation_id": "ev1", "state": "pending"}))
    started = trainer.start_evaluation(
        "retail",
        "step-40",
        mode="policy_only",
        policy_base_url="https://gw.example/v1",
        policy_api_key="model-key",
        policy_model="qwen-step-40",
        trials=2,
        idempotency_key="idem-1",
        transport=transport,
        **KEYS,
    )
    method, url, headers, body = transport.sent[0]
    assert started["evaluation_id"] == "ev1"
    assert (method, url) == ("POST", f"{BASE}/evaluations")
    assert body == {
        "env_name": "retail",
        "checkpoint_id": "step-40",
        "mode": "policy_only",
        "policy": {"base_url": "https://gw.example/v1", "api_key": "model-key", "model": "qwen-step-40"},
        "trials": 2,
    }
    assert headers["Idempotency-Key"] == "idem-1"
    assert "model-key" not in url and "model-key" not in headers.values()


def test_start_evaluation_names_its_training_run_only_when_given() -> None:
    transport = _Recorder((202, {"evaluation_id": "ev1"}), (202, {"evaluation_id": "ev2"}))
    for training_run in (" run-a ", None):
        trainer.start_evaluation(
            "retail", "c1", mode="policy_only", policy_base_url="https://gw.example/v1", policy_api_key="x",
            policy_model="qwen", training_run=training_run, transport=transport, **KEYS,
        )  # fmt: skip
    assert transport.sent[0][3]["training_run"] == "run-a"
    assert "training_run" not in transport.sent[1][3]
    with pytest.raises(ValueError, match="training_run"):
        trainer.start_evaluation(
            "retail", "c1", mode="policy_only", policy_base_url="https://gw.example/v1", policy_api_key="x",
            training_run="", transport=transport, **KEYS,
        )  # fmt: skip
    assert len(transport.sent) == 2


def test_a_refused_evaluation_raises_with_the_services_code() -> None:
    transport = _Recorder((400, {"error": "evaluation_tasks_fixed", "message": "The whole test split is scored."}))
    with pytest.raises(TrainerError) as refused:
        trainer.start_evaluation(
            "retail", "c1", mode="hosted_agent", policy_base_url="https://gw.example/v1", policy_api_key="x",
            transport=transport, **KEYS,
        )
    assert refused.value.code == "evaluation_tasks_fixed"


def test_evaluation_reads_once_and_returns_a_failed_one_without_raising() -> None:
    transport = _Recorder((200, {"evaluation_id": "ev1", "state": "failed", "pass_rate": None}))
    assert trainer.evaluation("ev1", transport=transport, **KEYS)["state"] == "failed"
    assert _routes(transport) == [("GET", f"{BASE}/evaluations/ev1")]


# --- the speech tool ----------------------------------------------------------------------------


def _speaking_service(name: str | None) -> Any:
    from tests.harness.trainer_fakes import Service

    class _Speaking(Service):
        def request(self, method: str, url: str, *, headers: Mapping[str, str], json_body: Any = None) -> tuple[int, Any]:
            status, body = super().request(method, url, headers=headers, json_body=json_body)
            if "/task_tools?format=" in url:
                body = {**body, "speech_tool": {"name": name} if name else None}
            return status, body

    return _Speaking()


def _said_through(service: Any) -> list[str]:
    return [body["name"] for url, body in service.calls if url.endswith("/call") and "message" in body["input"]]


def test_say_speaks_through_the_tool_the_environment_advertises() -> None:
    service = _speaking_service("send_message")
    with trainer.episode("Northwind", index=0, transport=service, keepalive_seconds=None, **KEYS) as ep:
        assert ep.speech_tool == "send_message"
        ep.say("hello")
        ep.say("again")
        ep.say("other", tool="whisper")
        ep.finish()
    assert _said_through(service) == ["send_message", "send_message", "whisper"]
    assert sum("/task_tools?format=openai" in url for url, _ in service.calls) == 1


def test_say_falls_back_to_say_when_no_speech_tool_is_advertised() -> None:
    service = _speaking_service(None)
    with trainer.episode("Northwind", index=0, transport=service, keepalive_seconds=None, **KEYS) as ep:
        assert ep.speech_tool is None
        ep.say("hello")
        ep.finish()
    assert _said_through(service) == ["say"]


def test_say_never_lists_tools_on_its_own_and_picks_the_speech_tool_up_from_a_provider_listing() -> None:
    service = _speaking_service("send_message")
    with trainer.episode("Northwind", index=0, transport=service, keepalive_seconds=None, **KEYS) as ep:
        ep.say("before")
        assert not any("/task_tools" in url for url, _ in service.calls)
        ep.tools(format="openai")
        ep.say("after")
        ep.finish()
    assert _said_through(service) == ["say", "send_message"]


def test_the_async_episode_names_and_uses_the_speech_tool() -> None:
    import asyncio

    from fi.alk.trainer_async import async_episode
    from tests.harness.trainer_fakes import AsyncService

    service = _speaking_service("send_message")

    async def play() -> str | None:
        async with async_episode("Northwind", index=0, transport=AsyncService(service), keepalive_seconds=None, **KEYS) as ep:
            name = await ep.speech_tool()
            await ep.say("hello")
            await ep.finish()
            return name

    assert asyncio.run(play()) == "send_message"
    assert _said_through(service) == ["send_message"]


# --- alk rl -------------------------------------------------------------------------------------


@pytest.fixture
def keys(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FI_API_KEY", "k")
    monkeypatch.setenv("FI_SECRET_KEY", "s")


def _cli(transport: _Recorder, *argv: str) -> int:
    return rl_cli.main([*argv, "--base-url", BASE], transport=transport)


@pytest.mark.parametrize(
    ("argv", "answer", "route"),
    [
        (["check-key", "retail"], {"ok": True}, ("GET", f"{BASE}/check_key?env_name=retail")),
        (["environments"], ["retail"], ("GET", f"{BASE}/list_environments")),
        (["tasks", "retail"], {"tasks": ["t1"]}, ("POST", f"{BASE}/retail/tasks")),
        (["sessions", "--env", "retail"], {"sessions": []}, ("GET", f"{BASE}/sessions?env_name=retail")),
        (["session", "s1"], {"status": "complete"}, ("GET", f"{BASE}/sessions/s1")),
        (["runs"], {"runs": []}, ("GET", f"{BASE}/runs")),
        (
            ["run", "r1", "--finished", "--tool-calls"],
            {"run_id": "r1", "episodes": []},
            ("GET", f"{BASE}/runs/r1/episodes?limit=500&offset=0&finished=true&include_tool_calls=true"),
        ),
        (["cancel", "r1"], {"state": "canceled"}, ("POST", f"{BASE}/runs/r1/cancel")),
        (["eval", "ev1"], {"state": "running"}, ("GET", f"{BASE}/evaluations/ev1")),
        (["finish", "retail", "run-a", "--checkpoint", "c1"], {"state": "finished"}, ("POST", f"{BASE}/training_runs/finish")),
    ],
)
def test_each_command_reaches_its_route_and_prints_json(
    keys: None, capsys: pytest.CaptureFixture[str], argv: list[str], answer: Any, route: tuple[str, str]
) -> None:
    transport = _Recorder((200, answer))
    assert _cli(transport, *argv) == 0
    assert _routes(transport) == [route]
    json.loads(capsys.readouterr().out)


def test_start_run_reads_the_model_key_from_the_named_variable_never_an_argument(
    keys: None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("MY_MODEL_KEY", "model-key")
    transport = _Recorder((201, {"run_id": "r1", "state": "queued"}))
    code = _cli(
        transport,
        "start-run", "retail",
        "--policy-base-url", "https://gw.example/v1",
        "--policy-api-key-env", "MY_MODEL_KEY",
        "--policy-model", "qwen",
        "--task", "t1", "--task", "t2",
        "--trials", "4", "--parallelism", "2",
        "--training-run", "run-a", "--round", "3", "--checkpoint", "c3",
    )  # fmt: skip
    assert code == 0
    body = transport.sent[0][3]
    assert body["policy"] == {"base_url": "https://gw.example/v1", "api_key": "model-key", "model": "qwen"}
    assert (body["task_specs"], body["trials"], body["parallelism"]) == (["t1", "t2"], 4, 2)
    assert (body["training_run"], body["round"], body["checkpoint"]) == ("run-a", 3, "c3")
    assert "release_digest" not in body
    assert "model-key" not in capsys.readouterr().out


def test_start_run_pins_the_release_digest_when_given(keys: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FI_POLICY_API_KEY", "model-key")
    transport = _Recorder((201, {"run_id": "r1", "state": "queued"}))
    code = _cli(
        transport, "start-run", "retail", "--policy-base-url", "https://gw.example/v1", "--release-digest", "sha256:abc",
    )  # fmt: skip
    assert code == 0
    assert transport.sent[0][3]["release_digest"] == "sha256:abc"


class _Unreachable(_Recorder):
    def request(self, method: str, url: str, *, headers: Mapping[str, str], json_body: Any = None) -> tuple[int, Any]:
        self.sent.append((method, url, dict(headers), json_body))
        raise requests.exceptions.ConnectionError("connection refused")


def test_a_network_error_prints_one_line_and_exits_one(keys: None, capsys: pytest.CaptureFixture[str]) -> None:
    assert _cli(_Unreachable(), "environments") == 1
    printed = capsys.readouterr()
    assert printed.out == "" and printed.err.startswith("alk rl: ") and "Traceback" not in printed.err


def test_a_missing_model_key_stops_before_any_call(
    keys: None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("FI_POLICY_API_KEY", raising=False)
    transport = _Recorder()
    code = _cli(transport, "eval-start", "retail", "c1", "--mode", "hosted_agent", "--policy-base-url", "https://gw.example/v1")
    assert code == 1 and transport.sent == []
    assert "FI_POLICY_API_KEY" in capsys.readouterr().err


def test_eval_start_sends_the_mode_and_checkpoint(keys: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FI_POLICY_API_KEY", "model-key")
    transport = _Recorder((202, {"evaluation_id": "ev1"}))
    code = _cli(
        transport, "eval-start", "retail", "c1", "--mode", "policy_only",
        "--policy-base-url", "https://gw.example/v1", "--policy-model", "qwen",
    )  # fmt: skip
    assert code == 0
    body = transport.sent[0][3]
    assert (body["checkpoint_id"], body["mode"], body["policy"]["model"]) == ("c1", "policy_only", "qwen")


def test_eval_start_sends_the_training_run_only_when_given(keys: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FI_POLICY_API_KEY", "model-key")
    transport = _Recorder((202, {"evaluation_id": "ev1"}), (202, {"evaluation_id": "ev2"}))
    args = ["eval-start", "retail", "c1", "--mode", "policy_only", "--policy-base-url", "https://gw.example/v1",
            "--policy-model", "qwen"]  # fmt: skip
    assert _cli(transport, *args, "--training-run", "run-a") == 0
    assert _cli(transport, *args) == 0
    assert transport.sent[0][3]["training_run"] == "run-a"
    assert "training_run" not in transport.sent[1][3]


def test_finish_without_a_model_endpoint_sends_no_policy(keys: None) -> None:
    transport = _Recorder((200, {"state": "finished", "evaluation_id": None}))
    assert _cli(transport, "finish", "retail", "run-a") == 0
    assert transport.sent[0][3] == {"env_name": "retail", "training_run": "run-a"}


def test_finish_with_a_model_endpoint_but_no_model_name_says_which_flag_is_missing(
    keys: None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("FI_POLICY_API_KEY", "model-key")
    transport = _Recorder()
    code = _cli(transport, "finish", "retail", "run-a", "--checkpoint", "c1", "--policy-base-url", "https://gw.example/v1")
    assert code == 1 and transport.sent == []
    assert "--policy-model" in capsys.readouterr().err


def test_a_refusal_prints_the_services_words_and_exits_one(keys: None, capsys: pytest.CaptureFixture[str]) -> None:
    transport = _Recorder((404, {"error": "run_not_found", "message": "No such run."}))
    assert _cli(transport, "cancel", "r9") == 1
    printed = capsys.readouterr()
    assert printed.out == "" and "run_not_found" in printed.err


def test_run_wait_with_finished_waits_then_reads_only_the_finished_episodes(
    keys: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(trainer.time, "sleep", lambda _: None)
    transport = _Recorder(
        (200, {"run_id": "r1", "state": "failed", "episodes": [{"finished": True}, {"finished": False}]}),
        (200, {"run_id": "r1", "state": "failed", "episodes": [{"finished": True}]}),
    )
    assert _cli(transport, "run", "r1", "--wait", "--finished") == 0
    assert [url for _, url in _routes(transport)] == [
        f"{BASE}/runs/r1/episodes?limit=500&offset=0",
        f"{BASE}/runs/r1/episodes?limit=500&offset=0&finished=true",
    ]


@pytest.mark.parametrize("argv", [["run", "r1", "--timeout", "5"], ["eval", "ev1", "--timeout", "5"]])
def test_a_timeout_without_wait_is_refused_before_any_call(
    keys: None, capsys: pytest.CaptureFixture[str], argv: list[str]
) -> None:
    transport = _Recorder()
    assert _cli(transport, *argv) == 1 and transport.sent == []
    assert "--wait" in capsys.readouterr().err


def test_eval_start_for_a_model_on_its_own_needs_the_model_name(
    keys: None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("FI_POLICY_API_KEY", "model-key")
    transport = _Recorder((202, {"evaluation_id": "ev1"}))
    args = ["eval-start", "retail", "c1", "--policy-base-url", "https://gw.example/v1"]
    assert _cli(transport, *args, "--mode", "policy_only") == 1 and transport.sent == []
    assert "--policy-model" in capsys.readouterr().err
    assert _cli(transport, *args, "--mode", "hosted_agent") == 0
    assert "model" not in transport.sent[0][3]["policy"]


def test_run_wait_polls_to_the_end(keys: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(trainer.time, "sleep", lambda _: None)
    transport = _Recorder(
        (200, {"run_id": "r1", "state": "running", "episodes": []}),
        (200, {"run_id": "r1", "state": "completed", "episodes": []}),
    )
    assert _cli(transport, "run", "r1", "--wait") == 0
    assert len(transport.sent) == 2


def test_alk_dispatches_rl_to_the_rl_command(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[list[str]] = []
    monkeypatch.setattr(rl_cli, "main", lambda argv: seen.append(list(argv)) or 0)
    assert alk_main(["rl", "environments"]) == 0
    assert seen == [["environments"]]
