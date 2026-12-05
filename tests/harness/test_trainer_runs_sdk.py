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
        f"{BASE}/runs/r1/episodes",
        f"{BASE}/sessions/s1",
    ]


def test_another_organizations_run_reads_as_unknown() -> None:
    transport = _Recorder((404, {"error": "run_not_found", "message": "No such run."}))
    with pytest.raises(TrainerError, match="404"):
        run_episodes("r9", transport=transport, **KEYS)
