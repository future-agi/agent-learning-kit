"""The SDK's "train my model" calls and the session record read, against a recording transport.

The rules under test: the model key goes out once and only in the body, a retry carries its
Idempotency-Key, a refusal surfaces Platform's code, and a full organization is waited out.
"""

from __future__ import annotations

from typing import Any, Iterator, Mapping

import pytest

from fi.alk import trainer as trainer_module
from fi.alk.trainer import TrainerError, run_episodes, session_record, start_run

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
        status, body = self.answers.pop(0)
        if isinstance(body, Exception):
            raise body
        return status, body

    def stream(
        self, *args: Any, **kwargs: Any
    ) -> Iterator[tuple[str, str]]:  # pragma: no cover - unused
        raise AssertionError("no stream in these calls")


def test_a_run_sends_the_model_endpoint_once_in_the_body_and_returns_the_run() -> None:
    transport = _Recorder((201, {"run_id": "r1", "state": "queued", "episodes": 1}))
    run = start_run(
        "Northwind",
        policy_base_url="https://gw.example/v1",
        policy_api_key="model-key",
        tasks=["t1"],
        idempotency_key="idem-1",
        transport=transport,
        **KEYS,
    )
    method, url, headers, body = transport.sent[0]
    assert (method, url) == ("POST", f"{BASE}/runs")
    assert body == {
        "env_name": "Northwind",
        "trials": 1,
        "task_specs": ["t1"],
        "policy": {"base_url": "https://gw.example/v1", "api_key": "model-key"},
    }
    assert headers["Idempotency-Key"] == "idem-1"
    assert "model-key" not in url and "model-key" not in headers.values()
    assert run == {"run_id": "r1", "state": "queued", "episodes": 1}


def test_a_refused_run_raises_with_platforms_code() -> None:
    transport = _Recorder((403, {"error": "test_split_refused", "message": "held out"}))
    with pytest.raises(TrainerError) as refused:
        start_run(
            "N",
            policy_base_url="https://gw.example/v1",
            policy_api_key="x",
            transport=transport,
            **KEYS,
        )
    assert refused.value.code == "test_split_refused"


def test_a_full_organization_is_waited_out_before_the_run_starts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    waited: list[float] = []
    monkeypatch.setattr(trainer_module, "_sleep", waited.append)
    transport = _Recorder(
        (0, trainer_module.CapacityFull(30.0)), (201, {"run_id": "r2"})
    )
    run = start_run(
        "N",
        policy_base_url="https://gw.example/v1",
        policy_api_key="x",
        transport=transport,
        **KEYS,
    )
    assert run["run_id"] == "r2" and waited and waited[0] >= 30.0


def test_episodes_and_a_session_record_are_read_by_id() -> None:
    transport = _Recorder(
        (200, {"run_id": "r1", "episodes": [{"reward": 1.0}]}),
        (200, {"status": "complete"}),
    )
    assert run_episodes("r1", transport=transport, **KEYS)["episodes"] == [
        {"reward": 1.0}
    ]
    assert session_record("s1", transport=transport, **KEYS) == {"status": "complete"}
    assert [url for _, url, _, _ in transport.sent] == [
        f"{BASE}/runs/r1/episodes?limit=500&offset=0",
        f"{BASE}/sessions/s1",
    ]


def test_run_episodes_pages_across_128_episodes() -> None:
    first_page = [{"episode_id": f"ep-{i}", "reward": 1.0} for i in range(100)]
    second_page = [{"episode_id": f"ep-{i}", "reward": 0.0} for i in range(100, 128)]
    transport = _Recorder(
        (
            200,
            {
                "run_id": "r128",
                "state": "completed",
                "episodes": first_page,
                "total": 128,
                "has_more": True,
                "next_offset": 100,
            },
        ),
        (
            200,
            {
                "run_id": "r128",
                "state": "completed",
                "episodes": second_page,
                "total": 128,
                "has_more": False,
                "next_offset": None,
            },
        ),
    )
    result = run_episodes("r128", transport=transport, **KEYS)
    assert len(result["episodes"]) == 128
    assert result["episodes"][0]["episode_id"] == "ep-0"
    assert result["episodes"][127]["episode_id"] == "ep-127"
    assert result["has_more"] is False
    assert result["next_offset"] is None
    assert [url for _, url, _, _ in transport.sent] == [
        f"{BASE}/runs/r128/episodes?limit=500&offset=0",
        f"{BASE}/runs/r128/episodes?limit=500&offset=100",
    ]


def test_run_episodes_falls_back_to_page_len_when_next_offset_omitted() -> None:
    transport = _Recorder(
        (
            200,
            {
                "run_id": "r-fallback",
                "episodes": [{"episode_id": "ep-0"}, {"episode_id": "ep-1"}],
                "has_more": True,
            },
        ),
        (
            200,
            {
                "run_id": "r-fallback",
                "episodes": [{"episode_id": "ep-2"}],
                "has_more": False,
            },
        ),
    )
    result = run_episodes("r-fallback", transport=transport, **KEYS)
    assert [ep["episode_id"] for ep in result["episodes"]] == ["ep-0", "ep-1", "ep-2"]
    assert [url for _, url, _, _ in transport.sent] == [
        f"{BASE}/runs/r-fallback/episodes?limit=500&offset=0",
        f"{BASE}/runs/r-fallback/episodes?limit=500&offset=2",
    ]


def test_another_organizations_run_reads_as_unknown() -> None:
    transport = _Recorder((404, {"error": "run_not_found", "message": "No such run."}))
    with pytest.raises(TrainerError, match="404"):
        run_episodes("r9", transport=transport, **KEYS)


def test_start_run_sends_optional_labels_in_body() -> None:
    transport = _Recorder((201, {"run_id": "r3", "state": "queued"}))
    start_run(
        "Northwind",
        policy_base_url="https://gw.example/v1",
        policy_api_key="model-key",
        training_run="qwen-grpo-dec10",
        round=4,
        checkpoint="ckpt-4",
        transport=transport,
        **KEYS,
    )
    _, _, _, body = transport.sent[0]
    assert body["training_run"] == "qwen-grpo-dec10"
    assert body["round"] == 4
    assert body["checkpoint"] == "ckpt-4"


def test_finish_training_run_with_and_without_policy() -> None:
    from fi.alk.trainer import finish_training_run

    transport = _Recorder(
        (200, {"training_run": "qwen-grpo-dec10", "state": "finished", "evaluation_id": None}),
        (200, {"training_run": "qwen-grpo-dec10", "state": "finished", "evaluation_id": "eval-1"}),
    )
    res1 = finish_training_run("Northwind", "qwen-grpo-dec10", checkpoint="ckpt-1", transport=transport, **KEYS)
    assert res1["evaluation_id"] is None
    method1, url1, _, body1 = transport.sent[0]
    assert (method1, url1) == ("POST", f"{BASE}/training_runs/finish")
    assert body1 == {"env_name": "Northwind", "training_run": "qwen-grpo-dec10", "checkpoint": "ckpt-1"}

    res2 = finish_training_run(
        "Northwind",
        "qwen-grpo-dec10",
        checkpoint="ckpt-2",
        policy_base_url="https://gw.example/v1",
        policy_api_key="model-key",
        policy_model="qwen-ckpt-2",
        transport=transport,
        **KEYS,
    )
    assert res2["evaluation_id"] == "eval-1"
    _, _, _, body2 = transport.sent[1]
    assert body2["policy"] == {
        "base_url": "https://gw.example/v1",
        "api_key": "model-key",
        "model": "qwen-ckpt-2",
    }

    with pytest.raises(ValueError, match="policy_base_url"):
        finish_training_run(
            "Northwind",
            "qwen-grpo-dec10",
            checkpoint="ckpt-2",
            policy_base_url="https://gw.example/v1",
            transport=transport,
            **KEYS,
        )


def test_episode_sends_label_headers_and_validates_inputs() -> None:
    from fi.alk.trainer import episode
    from tests.harness.trainer_fakes import Service

    class _HeaderService(Service):
        def __init__(self) -> None:
            super().__init__()
            self.stream_headers: list[tuple[str, dict[str, str]]] = []

        def stream(self, method: str, url: str, *, headers: Mapping[str, str], json_body: Any = None) -> Iterator[tuple[str, str]]:
            self.stream_headers.append((url, dict(headers)))
            return super().stream(method, url, headers=headers, json_body=json_body)

    svc = _HeaderService()
    with episode(
        "Northwind",
        index=0,
        training_run="qwen-run",
        round=3,
        checkpoint="step-3",
        transport=svc,
        keepalive_seconds=None,
        **KEYS,
    ) as ep:
        ep.finish()

    create_session = [hdrs for url, hdrs in svc.stream_headers if url.endswith("/create_session")][0]
    assert create_session["X-FI-Training-Run"] == "qwen-run"
    assert create_session["X-FI-Round"] == "3"
    assert create_session["X-FI-Checkpoint"] == "step-3"

    svc_unlabelled = _HeaderService()
    with episode("Northwind", index=0, transport=svc_unlabelled, keepalive_seconds=None, **KEYS) as ep:
        ep.finish()
    unlabelled_headers = [hdrs for url, hdrs in svc_unlabelled.stream_headers if url.endswith("/create_session")][0]
    assert "X-FI-Training-Run" not in unlabelled_headers
    assert "X-FI-Round" not in unlabelled_headers
    assert "X-FI-Checkpoint" not in unlabelled_headers

    for bad_kwargs in (
        {"training_run": ""},
        {"training_run": "   "},
        {"training_run": "x" * 129},
        {"training_run": "тест"},
        {"training_run": "bad\nrun"},
        {"round": -1},
        {"round": True},
        {"checkpoint": ""},
        {"checkpoint": "  \t "},
        {"checkpoint": "y" * 129},
        {"checkpoint": "ckpt-тест"},
    ):
        with pytest.raises(ValueError):
            with episode("Northwind", index=0, transport=Service(), keepalive_seconds=None, **bad_kwargs, **KEYS):
                pass

    svc_padded = _HeaderService()
    with episode(
        "Northwind",
        index=0,
        training_run="  qwen-run  ",
        checkpoint=" step-3 ",
        transport=svc_padded,
        keepalive_seconds=None,
        **KEYS,
    ) as ep:
        ep.finish()
    padded_headers = [hdrs for url, hdrs in svc_padded.stream_headers if url.endswith("/create_session")][0]
    assert padded_headers["X-FI-Training-Run"] == "qwen-run"
    assert padded_headers["X-FI-Checkpoint"] == "step-3"
