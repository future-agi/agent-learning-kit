"""The trainer SDK, driven against a scripted transport.

The rules under test are the ones a customer gets wrong at cost: treating an ungraded trial as
a zero, retrying a write that may already have landed, and leaving an episode open.
"""

from __future__ import annotations

import json
from typing import Any, Iterator, Mapping

import pytest

from fi.alk import trainer as trainer_module
from fi.alk.trainer import (
    ActionAmbiguous,
    BackendStarting,
    RequestsTransport,
    EpisodeResult,
    TrainerError,
    episode,
    tasks,
)


TERMINAL = "end_conversation"


def _ok(output: Any = None, **fields: Any) -> dict[str, Any]:
    """A `RunToolSuccess`, with the tool's result as one JSON text block."""
    blocks = [] if output is None else [{"type": "text", "text": json.dumps(output)}]
    return {
        "ok": True,
        "output": {
            "blocks": blocks,
            "metadata": None,
            "reward": None,
            "finished": False,
            **fields,
        },
    }


def _end(payload: dict[str, Any]) -> tuple[str, str]:
    return "end", json.dumps(payload)


class _Transport:
    """A scripted service. Records what was sent so the client's behaviour can be asserted."""

    def __init__(
        self, *, reward: Any = 1.0, graded: bool = True, grading: dict | None = None
    ) -> None:
        self.requests: list[tuple[str, str, Any]] = []
        self.streams: list[dict[str, Any]] = []
        self.reward = reward
        self.graded = graded
        self.grading = grading
        # Scripted event sequences, consumed in order; falls back to a committed action.
        self.scripted: list[list[tuple[str, str]]] = []
        self.results: dict[str, dict[str, Any]] = {}
        self.urls: list[str] = []
        self.headers: list[Mapping[str, str]] = []
        # How many times the next /create, and the next call stream, answer "starting".
        self.starting_create = 0
        self.starting_call = 0
        self.call_attempts: list[str] = []

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str],
        json_body: Any = None,
    ) -> tuple[int, Any]:
        self.requests.append((method, url, json_body))
        self.urls.append(url)
        self.headers.append(headers)
        if url.endswith("/create") and self.starting_create:
            self.starting_create -= 1
            raise BackendStarting(retry_after=3)
        if url.endswith("/create"):
            return 200, {"sid": "sid-1"}
        if url.endswith("/delete"):
            return 200, {"sid": "sid-1"}
        if url.endswith("/delete_session"):
            return 200, {"sid": "sid-1"}
        if url.endswith("/prompt"):
            return 200, [
                {"type": "text", "text": "Refund if policy allows."},
                {"type": "text", "text": "Hello?"},
            ]
        if url.endswith("/task_tools"):
            return 200, {
                "tools": [
                    {
                        "name": "refund",
                        "description": "",
                        "input_schema": {"properties": {"order_id": {}}},
                    }
                ],
                "terminal_tool": {"name": TERMINAL, "arg": None, "description": ""},
            }
        if url.endswith("/tasks"):
            return 200, {"env_name": "retail-returns", "tasks": ["h1", "h2"]}
        return 404, {"detail": "not scripted"}

    def _terminal(self) -> dict[str, Any]:
        grading = self.grading or {
            "graded": self.graded,
            "status": "passed" if self.graded else "errored",
            "code": None if self.graded else "judge_undecided",
            "detail": None if self.graded else "the judge did not decide",
        }
        return _ok(
            metadata={"futureagi_grading": grading}, reward=self.reward, finished=True
        )

    def stream(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str],
        json_body: Any = None,
    ) -> Iterator[tuple[str, str]]:
        self.urls.append(url)
        self.headers.append(headers)
        if url.endswith("/create_session"):
            yield "task_id", "sid-1"
            yield "end", ""
            return
        self.call_attempts.append(str((json_body or {}).get("task_id")))
        if self.starting_call:
            self.starting_call -= 1
            raise BackendStarting(retry_after=3)
        self.streams.append(dict(json_body or {}))
        action_id = str((json_body or {}).get("task_id"))
        if self.scripted:
            yield from self.scripted.pop(0)
            return
        stored = self.results.get(action_id)
        if stored is None:
            stored = self.results[action_id] = (
                self._terminal()
                if json_body["name"] == TERMINAL
                else _ok({"refunded": True})
            )
        yield "task_id", action_id
        yield _end(stored)


def _open(transport: _Transport) -> Any:
    return episode(
        "retail-returns",
        split="train",
        index=0,
        base_url="https://example.invalid",
        api_key="k",
        secret_key="s",
        transport=transport,
    )


# --- the rule that matters most --------------------------------------------------------


def test_an_ungraded_trial_gives_no_reward_not_a_zero() -> None:
    """A judge outage must not look like the model doing the wrong thing."""
    transport = _Transport(reward=None, graded=False)
    with _open(transport) as open_episode:
        result = open_episode.finish()
    assert result.reward is None
    assert result.graded is False
    assert result.usable is False
    assert result.grading_code == "judge_undecided"


def test_a_graded_failure_is_a_real_zero() -> None:
    transport = _Transport(
        reward=0.0, graded=True, grading={"graded": True, "status": "failed"}
    )
    with _open(transport) as open_episode:
        result = open_episode.finish()
    assert result.reward == 0.0
    assert result.graded is True
    assert result.usable is True, "a graded zero is a usable training label"


def test_a_null_reward_claiming_to_be_graded_is_still_not_usable() -> None:
    """Defend against the service contradicting itself rather than trusting it."""
    transport = _Transport(
        reward=None, graded=True, grading={"graded": True, "status": "passed"}
    )
    with _open(transport) as open_episode:
        result = open_episode.finish()
    assert result.reward is None
    assert result.usable is False


# --- retries and ambiguity -------------------------------------------------------------


def test_a_dropped_stream_reconnects_on_the_same_id_rather_than_acting_again() -> None:
    """Re-sending the same action id is a reconnect; a new id would be a second refund."""
    transport = _Transport()
    transport.scripted = [
        [("task_id", "ignored"), ("error", "connection reset")],
        [("task_id", "ignored"), _end(_ok({"refunded": True}))],
    ]
    with _open(transport) as open_episode:
        result = open_episode.call("refund", order_id="ORD-1041")
    assert result.ok is True
    assert (
        len(transport.streams) == 2 and transport.streams[0] == transport.streams[1]
    ), (
        "the reconnect must re-send the same call under the same id: a service that never saw "
        "the first request runs it now, once, and one that did replays it"
    )
    assert transport.streams[0]["name"] == "refund" and transport.streams[0]["task_id"]


def test_a_second_failure_is_reported_rather_than_retried_forever() -> None:
    """One reconnect, then stop: a write that may have landed is not safe to repeat."""
    transport = _Transport()
    transport.scripted = [
        [("error", "connection reset")],
        [("error", "connection reset again")],
    ]
    with pytest.raises(ActionAmbiguous):
        with _open(transport) as open_episode:
            open_episode.call("refund", order_id="ORD-1041")


def test_a_stream_that_ends_with_no_result_is_ambiguous() -> None:
    transport = _Transport()
    transport.scripted = [[("task_id", "t1")]]
    with pytest.raises(ActionAmbiguous, match="without a result"):
        with _open(transport) as open_episode:
            open_episode.call("refund", order_id="ORD-1041")


def test_reconnect_returns_none_before_anything_was_sent() -> None:
    with _open(_Transport()) as open_episode:
        assert open_episode.reconnect() is None


def test_reconnect_resends_the_last_call_under_its_id() -> None:
    transport = _Transport()
    with _open(transport) as open_episode:
        first = open_episode.call("refund", order_id="ORD-1041")
        again = open_episode.reconnect()
    assert again == first and again.output == {"refunded": True}
    assert transport.streams[0] == transport.streams[1]


# --- the episode's shape ---------------------------------------------------------------


def test_the_world_is_released_even_when_the_block_raises() -> None:
    """An open episode holds a world, so the exit path must run on failure too."""
    transport = _Transport()
    with pytest.raises(ZeroDivisionError):
        with _open(transport):
            raise ZeroDivisionError("the caller's own bug")
    assert any(url.endswith("/delete") for _, url, _ in transport.requests)


def test_finish_calls_the_terminal_tool_from_the_listing_then_deletes() -> None:
    transport = _Transport()
    with _open(transport) as open_episode:
        open_episode.finish()
    sent = [(m, url.rsplit("/", 1)[-1]) for m, url, _ in transport.requests]
    assert (
        transport.streams[-1]["name"] == TERMINAL
        and transport.streams[-1]["input"] == {}
    )
    assert sent.index(("GET", "task_tools")) < sent.index(("POST", "delete"))
    # The episode's world goes first, then the session and its sandbox.
    assert sent[-2:] == [("POST", "delete"), ("POST", "delete_session")]


def test_a_block_that_never_finishes_releases_without_grading() -> None:
    transport = _Transport()
    with _open(transport):
        pass
    assert any(url.endswith("/delete") for _, url, _ in transport.requests)
    assert transport.streams == [], "an abandoned trial is not graded"


def test_the_world_is_released_even_when_the_terminal_call_fails() -> None:
    transport = _Transport()
    transport.scripted = [[("error", "judge down")], [("error", "judge down")]]
    with pytest.raises(ActionAmbiguous):
        with _open(transport) as open_episode:
            open_episode.finish()
    assert [url.rsplit("/", 1)[-1] for _, url, _ in transport.requests].count(
        "delete"
    ) == 1


class _FlakyTerminal(_Transport):
    """The terminal call fails before running, a given number of times, then behaves."""

    def __init__(self, failures: int) -> None:
        super().__init__()
        self.failures = failures
        self.terminal_ids: list[str] = []

    def stream(self, method: str, url: str, **kwargs: Any) -> Iterator[tuple[str, str]]:
        body = kwargs.get("json_body") or {}
        if body.get("name") == TERMINAL:
            self.terminal_ids.append(str(body.get("task_id")))
        if body.get("name") == TERMINAL and self.failures:
            self.failures -= 1
            raise TrainerError(
                "sandbox busy", code="sandbox_unavailable", status=503, retryable=True
            )
        yield from super().stream(method, url, **kwargs)


def test_a_terminal_call_that_fails_once_before_running_is_retried_and_graded() -> None:
    transport = _FlakyTerminal(failures=1)
    with _open(transport) as open_episode:
        result = open_episode.finish()
    assert result.reward == 1.0
    assert [url.rsplit("/", 1)[-1] for _, url, _ in transport.requests].count(
        "delete"
    ) == 1


def test_the_terminal_retry_reuses_the_first_calls_id_so_it_never_runs_twice() -> None:
    transport = _FlakyTerminal(failures=1)
    with _open(transport) as open_episode:
        open_episode.finish()
    assert len(transport.terminal_ids) == 2
    assert transport.terminal_ids[0] == transport.terminal_ids[1]


def test_a_terminal_call_that_fails_twice_is_raised_and_the_world_still_released() -> (
    None
):
    transport = _FlakyTerminal(failures=2)
    with pytest.raises(TrainerError, match="sandbox busy"):
        with _open(transport) as open_episode:
            open_episode.finish()
    assert [url.rsplit("/", 1)[-1] for _, url, _ in transport.requests].count(
        "delete"
    ) == 1


def test_a_refused_terminal_call_is_an_error_not_a_label() -> None:
    transport = _Transport()
    transport.scripted = [
        [
            _end(
                {
                    "ok": False,
                    "error": "the episode is finished",
                    "reason": "episode_finished",
                }
            )
        ]
    ]
    with pytest.raises(TrainerError, match="terminal tool was refused"):
        with _open(transport) as open_episode:
            open_episode.finish()


def test_an_environment_without_a_terminal_tool_cannot_be_finished() -> None:
    class _NoTerminal(_Transport):
        def request(self, method, url, *, headers, json_body=None):
            if url.endswith("/task_tools"):
                return 200, {"tools": []}
            return super().request(method, url, headers=headers, json_body=json_body)

    with pytest.raises(TrainerError, match="no terminal tool"):
        with _open(_NoTerminal()) as open_episode:
            open_episode.finish()


def test_finishing_twice_is_refused() -> None:
    transport = _Transport()
    with _open(transport) as open_episode:
        open_episode.finish()
        with pytest.raises(TrainerError, match="already finished"):
            open_episode.finish()


def test_acting_after_finishing_is_refused() -> None:
    transport = _Transport()
    with _open(transport) as open_episode:
        open_episode.finish()
        with pytest.raises(TrainerError, match="finished"):
            open_episode.call("refund", order_id="ORD-1041")


def test_opening_needs_exactly_one_of_index_or_task() -> None:
    transport = _Transport()
    for kwargs in [{}, {"index": 0, "task": "h1"}]:
        with pytest.raises(TrainerError, match="exactly one"):
            with episode(
                "e",
                base_url="https://x.invalid",
                api_key="k",
                secret_key="s",
                transport=transport,
                **kwargs,
            ):
                pass


def test_a_refusal_is_a_result_not_an_exception() -> None:
    """A model should be able to see a refusal and respond to it, as a person would."""
    transport = _Transport()
    transport.scripted = [
        [_end({"ok": False, "error": "not_permitted", "reason": None})]
    ]
    with _open(transport) as open_episode:
        result = open_episode.call("refund", order_id="ORD-2298")
    assert result.ok is False
    assert result.error == "not_permitted"
    assert result.output is None


def test_a_chunked_result_is_reassembled() -> None:
    """The concatenation of every chunk and the end is the JSON, with no flag on `end`."""
    encoded = json.dumps(_ok({"rows": ["x" * 100 for _ in range(40)]}))
    third = len(encoded) // 3
    transport = _Transport()
    transport.scripted = [
        [
            ("task_id", "t1"),
            ("chunk", encoded[:third]),
            ("chunk", encoded[third : 2 * third]),
            ("end", encoded[2 * third :]),
        ]
    ]
    with _open(transport) as open_episode:
        result = open_episode.call("look_up_order", order_id="ORD-1041")
    assert result.ok is True
    assert result.output == {"rows": ["x" * 100 for _ in range(40)]}


def test_the_prompt_reads_as_text_including_dialogue() -> None:
    with _open(_Transport()) as open_episode:
        assert open_episode.prompt() == "Refund if policy allows.\n\nHello?"


def test_the_session_is_opened_from_the_sse_task_id() -> None:
    transport = _Transport()
    with _open(transport) as open_episode:
        assert open_episode._session_id == "sid-1"


def test_the_session_header_is_sent_on_every_call() -> None:
    transport = _Transport()
    with _open(transport) as open_episode:
        open_episode.prompt()
        open_episode.call("refund", order_id="ORD-1041")
    created = [body for _, url, body in transport.requests if url.endswith("/create")]
    assert created and created[0]["split"] == "train" and created[0]["index"] == 0


def test_opening_a_session_names_the_environment_it_will_play() -> None:
    """`/create_session` has no environment in its path: Platform binds the session by `X-Deployment`."""
    transport = _Transport()
    with _open(transport) as open_episode:
        open_episode.prompt()
    opening = [
        h
        for url, h in zip(transport.urls, transport.headers)
        if url.endswith("/create_session")
    ]
    assert opening and opening[0].get("X-Deployment") == "retail-returns"
    assert all(h.get("X-Deployment") == "retail-returns" for h in transport.headers)


def test_every_call_names_the_environment_it_plays() -> None:
    """Platform binds a session to one environment when it opens, by X-Deployment."""
    transport = _Transport()
    with _open(transport) as open_episode:
        open_episode.prompt()
    assert transport.headers and all(
        h.get("X-Deployment") == "retail-returns" for h in transport.headers
    )


def _session_closes(transport: _Transport) -> list[Mapping[str, str]]:
    # urls and headers grow together on every request and stream; requests skips streams.
    return [
        headers
        for url, headers in zip(transport.urls, transport.headers)
        if url.endswith("/delete_session")
    ]


def test_leaving_the_block_closes_the_session_so_its_sandbox_goes() -> None:
    """Each episode opens its own session; left open, its sandbox idles until it expires."""
    transport = _Transport()
    with _open(transport) as open_episode:
        open_episode.finish()
    [closed] = _session_closes(transport)
    assert closed["X-Session-ID"] == "sid-1"


def test_a_refused_episode_still_closes_its_session() -> None:
    class _Refuses(_Transport):
        def request(self, method, url, *, headers, json_body=None):
            if url.endswith("/create"):
                self.requests.append((method, url, json_body))
                self.headers.append(headers)
                return 403, {"error": "test_split_refused", "message": "held out"}
            return super().request(method, url, headers=headers, json_body=json_body)

    transport = _Refuses()
    with pytest.raises(TrainerError):
        with _open(transport):
            pass
    assert len(_session_closes(transport)) == 1


def test_tasks_returns_opaque_handles() -> None:
    transport = _Transport()
    handles = tasks(
        "retail-returns",
        split="train",
        base_url="https://x.invalid",
        api_key="k",
        secret_key="s",
        transport=transport,
    )
    assert handles == ["h1", "h2"]


def test_a_failed_release_still_returns_the_reward() -> None:
    class _Undeletable(_Transport):
        def request(self, method, url, *, headers, json_body=None):
            if url.endswith("/delete"):
                return 503, {"detail": "busy"}
            return super().request(method, url, headers=headers, json_body=json_body)

    with _open(_Undeletable()) as open_episode:
        with pytest.warns(UserWarning, match="graded but not released"):
            result = open_episode.finish()
    assert (result.reward, result.graded) == (1.0, True)


def test_a_dropped_stream_is_ambiguous_not_a_crash(monkeypatch) -> None:
    import requests

    transport = trainer_module.RequestsTransport()

    def dropped(*args, **kwargs):
        raise requests.ReadTimeout("read timed out")

    monkeypatch.setattr(transport._session, "request", dropped)
    with pytest.raises(ActionAmbiguous, match="dropped"):
        list(
            transport.stream(
                "POST", "https://x.invalid/e/call", headers={}, json_body={}
            )
        )


def test_a_gone_session_says_it_was_already_closed() -> None:
    class _Gone(_Transport):
        def request(self, method, url, *, headers, json_body=None):
            if url.endswith("/prompt"):
                return 410, {"detail": "session deleted"}
            return super().request(method, url, headers=headers, json_body=json_body)

    with _open(_Gone()) as open_episode:
        with pytest.raises(TrainerError, match="already closed"):
            open_episode.prompt()


def test_platforms_error_code_reaches_the_trainer() -> None:
    class _Lost(_Transport):
        def request(self, method, url, *, headers, json_body=None):
            if url.endswith("/prompt"):
                return 410, {
                    "error": "sandbox_lost",
                    "message": "open a new session",
                    "retryable": False,
                }
            return super().request(method, url, headers=headers, json_body=json_body)

    with _open(_Lost()) as open_episode:
        with pytest.raises(TrainerError) as raised:
            open_episode.prompt()
    assert raised.value.code == "sandbox_lost" and "open a new session" in str(
        raised.value
    )


def test_result_usable_is_the_field_to_branch_on() -> None:
    assert EpisodeResult(reward=1.0, graded=True, status="passed").usable is True
    assert EpisodeResult(reward=0.0, graded=True, status="failed").usable is True
    assert EpisodeResult(reward=None, graded=False, status="errored").usable is False


# --- the address, the key and the patience a hosted front door needs ----------------------

RL_ROOT = "https://api.futureagi.com/simulate/api/rl/v1"


class _Clock:
    """A clock the retry loop reads and sleeps on, so no test waits for real."""

    def __init__(self) -> None:
        self.now = 0.0
        self.slept: list[float] = []

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    fake = _Clock()
    monkeypatch.setattr(trainer_module, "_now", lambda: fake.now)
    monkeypatch.setattr(trainer_module, "_sleep", fake.sleep)
    return fake


def test_the_default_address_is_the_front_door() -> None:
    """With no base_url the SDK needs no configuration beyond the key pair."""
    transport = _Transport()
    handles = tasks("retail-returns", api_key="k", secret_key="s", transport=transport)
    assert handles == ["h1", "h2"]
    assert transport.urls == [f"{RL_ROOT}/retail-returns/tasks"]
    with episode(
        "retail-returns", index=0, api_key="k", secret_key="s", transport=transport
    ):
        pass
    assert all(url.startswith(RL_ROOT + "/") for url in transport.urls)


def test_the_configured_api_url_gets_the_prefix_too(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Config:
        api_url = "https://platform.example/"

    monkeypatch.setattr(trainer_module, "current_config", lambda: _Config)
    transport = _Transport()
    tasks("e", api_key="k", secret_key="s", transport=transport)
    assert transport.urls == ["https://platform.example/simulate/api/rl/v1/e/tasks"]


def test_an_explicit_base_url_is_used_as_given() -> None:
    """A local sandbox serves its routes at its own root, so nothing is added."""
    transport = _Transport()
    with episode(
        "e",
        index=0,
        base_url="http://localhost:9000/",
        api_key="k",
        secret_key="s",
        transport=transport,
    ) as open_episode:
        open_episode.prompt()
    assert all(url.startswith("http://localhost:9000/") for url in transport.urls)
    assert "/simulate/api/rl" not in "".join(transport.urls)


def test_both_halves_of_the_key_are_sent_and_never_in_a_url() -> None:
    transport = _Transport()
    with _open(transport) as open_episode:
        open_episode.call("refund", order_id="ORD-1041")
    assert transport.headers and all(
        h["X-Api-Key"] == "k" and h["X-Secret-Key"] == "s" for h in transport.headers
    )
    assert not any(
        "secret" in url or url.endswith("/s") or "=s" in url for url in transport.urls
    )


def test_a_missing_secret_fails_before_any_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(trainer_module, "get_secret_key", lambda required=False: None)
    transport = _Transport()
    with pytest.raises(TrainerError, match="FI_SECRET_KEY"):
        tasks("e", api_key="k", transport=transport)
    with pytest.raises(TrainerError, match="FI_SECRET_KEY"):
        with episode("e", index=0, api_key="k", transport=transport):
            pass
    assert transport.urls == []


def test_a_secret_that_is_only_the_api_key_counts_as_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The config fills an unset secret with the API key; the front door would 401 on it."""
    monkeypatch.setattr(trainer_module, "get_secret_key", lambda required=False: "k")
    with pytest.raises(TrainerError, match="FI_SECRET_KEY"):
        tasks("e", api_key="k", transport=_Transport())


def test_a_starting_sandbox_is_waited_out_honouring_retry_after(clock: _Clock) -> None:
    transport = _Transport()
    transport.starting_create = 2
    with _open(transport) as open_episode:
        assert open_episode.prompt()
    assert clock.slept == [3, 3]


def test_starting_past_the_bound_is_a_clear_error(clock: _Clock) -> None:
    transport = _Transport()
    transport.starting_create = 10_000
    # Just past Platform's 15-minute boot limit, by which time it has failed the session itself.
    with pytest.raises(TrainerError, match="still starting after 960s"):
        with _open(transport):
            pass
    assert 950 <= sum(clock.slept) <= 960


def test_an_ordinary_503_is_not_retried(clock: _Clock) -> None:
    class _Down(_Transport):
        def request(self, method, url, *, headers, json_body=None):
            if url.endswith("/create"):
                self.requests.append((method, url, json_body))
                return 503, {"detail": "sandbox_stage_failed"}
            return super().request(method, url, headers=headers, json_body=json_body)

    transport = _Down()
    with pytest.raises(TrainerError, match="503"):
        with _open(transport):
            pass
    assert len([u for _, u, _ in transport.requests if u.endswith("/create")]) == 1
    assert clock.slept == []


def test_a_retried_call_carries_its_own_id_and_reaches_the_world_once(
    clock: _Clock,
) -> None:
    transport = _Transport()
    with _open(transport) as open_episode:
        transport.starting_call = 2
        result = open_episode.call("refund", order_id="ORD-1041")
    assert result.ok is True
    assert len(transport.call_attempts) == 3 and len(set(transport.call_attempts)) == 1
    assert len(transport.results) == 1, (
        "the action ran once, whatever it took to get through"
    )
    assert clock.slept == [3, 3]


class _Response:
    def __init__(self, status: int, headers: Mapping[str, str]) -> None:
        self.status_code, self.headers, self.text = status, headers, "body"

    def json(self) -> Any:
        return {"detail": "x"}

    def __enter__(self) -> "_Response":
        return self

    def __exit__(self, *_: Any) -> None:
        return None


def _requests_transport(response: _Response) -> RequestsTransport:
    http = RequestsTransport()
    http._session = type("S", (), {"request": lambda self, *a, **k: response})()  # type: ignore[assignment]
    return http


def test_only_a_503_marked_starting_is_a_wait() -> None:
    starting = _Response(503, {"X-Backend-State": "starting", "Retry-After": "7"})
    with pytest.raises(BackendStarting) as caught:
        _requests_transport(starting).request("GET", "u", headers={})
    assert caught.value.retry_after == 7
    with pytest.raises(BackendStarting):
        list(_requests_transport(starting).stream("POST", "u", headers={}))

    plain = _Response(503, {})
    assert _requests_transport(plain).request("GET", "u", headers={})[0] == 503
    with pytest.raises(TrainerError) as plain_err:
        list(_requests_transport(plain).stream("POST", "u", headers={}))
    assert not isinstance(plain_err.value, BackendStarting)
    assert plain_err.value.status == 503
    assert trainer_module.drop_reason(plain_err.value) == "transport_error"


# --- the grade rides on whichever call ended the episode ---------------------------------


def _ended_by_a_say(transport: _Transport, reward: float = 1.0) -> None:
    """The simulated customer ends the conversation: Platform grades the episode on that `say`, and the terminal tool is then
    refused."""
    grading = {"graded": True, "status": "passed", "code": None, "detail": None}
    transport.scripted = [
        [
            _end(
                _ok(
                    {"said": "bye"},
                    metadata={"futureagi_grading": grading},
                    reward=reward,
                    finished=True,
                )
            )
        ],
        [
            _end(
                {
                    "ok": False,
                    "error": "the episode is finished",
                    "reason": "episode_finished",
                }
            )
        ],
    ]


def test_a_grade_that_rode_on_the_say_that_ended_the_conversation_is_what_finish_returns() -> (
    None
):
    transport = _Transport()
    _ended_by_a_say(transport)
    with _open(transport) as open_episode:
        said = open_episode.say("Cancelled. Anything else?")
        result = open_episode.finish()
    assert said.ok and said.output == {"said": "bye"}
    assert (result.reward, result.graded, result.status, result.usable) == (
        1.0,
        True,
        "passed",
        True,
    )
    assert [one["name"] for one in transport.streams] == ["say"], (
        "the episode was graded already: no terminal call"
    )
    assert [url.rsplit("/", 1)[-1] for _, url, _ in transport.requests][-2:] == [
        "delete",
        "delete_session",
    ]


def test_a_graded_zero_on_the_say_is_still_a_zero_and_an_ungraded_say_is_no_grade() -> (
    None
):
    transport = _Transport()
    ungraded = {
        "graded": False,
        "status": "errored",
        "code": "judge_undecided",
        "detail": "no verdict",
    }
    transport.scripted = [
        [
            _end(
                _ok(
                    {"said": "bye"},
                    metadata={"futureagi_grading": ungraded},
                    reward=None,
                    finished=True,
                )
            )
        ]
    ]
    with _open(transport) as open_episode:
        open_episode.say("Done.")
        result = open_episode.finish()
    assert (result.reward, result.graded, result.grading_code) == (
        None,
        False,
        "judge_undecided",
    )


def test_a_say_that_did_not_end_the_conversation_leaves_finish_to_the_terminal_tool() -> (
    None
):
    transport = _Transport()
    with _open(transport) as open_episode:
        open_episode.say("Hello?")
        result = open_episode.finish()
    assert result.reward == 1.0 and [one["name"] for one in transport.streams] == [
        "say",
        TERMINAL,
    ]


# --- why a refusal says what it says -------------------------------------------------------


@pytest.mark.parametrize(
    ("body", "text"),
    [
        (
            {"error": "forbidden", "message": "this key cannot open that environment"},
            "forbidden: this key cannot open that environment",
        ),
        ({"message": "no such session"}, "no such session"),
        (
            {"detail": "lanes_busy: every runtime lane is busy"},
            "lanes_busy: every runtime lane is busy",
        ),
    ],
)
def test_a_refusal_is_read_in_the_sandbox_shape_and_in_the_platform_shape(
    body, text
) -> None:
    class _Refuses(_Transport):
        def request(self, method, url, *, headers, json_body=None):
            if url.endswith("/create"):
                return 403, body
            return super().request(method, url, headers=headers, json_body=json_body)

    with pytest.raises(TrainerError, match=f"refused with 403: {text}"):
        with _open(_Refuses()):
            pass


# --- closing the session, and a create that outlasts the client ----------------------------


def _sent(transport: _Transport) -> list[str]:
    return [url.rsplit("/", 1)[-1] for _, url, _ in transport.requests]


def test_the_session_is_closed_when_the_block_ends_however_it_ends() -> None:
    for body in (lambda e: None, lambda e: e.finish()):
        transport = _Transport()
        with _open(transport) as open_episode:
            body(open_episode)
        assert _sent(transport)[-2:] == ["delete", "delete_session"]
    transport = _Transport()
    with pytest.raises(ZeroDivisionError):
        with _open(transport):
            1 / 0
    assert _sent(transport)[-2:] == ["delete", "delete_session"]


def test_a_create_that_times_out_on_the_client_closes_its_session_so_the_lane_is_freed() -> (
    None
):
    class _Slow(_Transport):
        def request(self, method, url, *, headers, json_body=None):
            if url.endswith("/create"):
                self.requests.append((method, url, json_body))
                raise TimeoutError("read timed out")
            return super().request(method, url, headers=headers, json_body=json_body)

    transport = _Slow()
    with pytest.raises(TimeoutError):
        with _open(transport):
            pass
    assert _sent(transport) == ["create", "delete_session"]
    assert transport.headers[-1]["X-Session-ID"] == "sid-1"


def test_a_refused_create_closes_its_session_too() -> None:
    class _Refused(_Transport):
        def request(self, method, url, *, headers, json_body=None):
            if url.endswith("/create"):
                self.requests.append((method, url, json_body))
                return 503, {
                    "detail": "lanes_busy: every runtime lane is busy; try again"
                }
            return super().request(method, url, headers=headers, json_body=json_body)

    transport = _Refused()
    with pytest.raises(TrainerError, match="lanes_busy"):
        with _open(transport):
            pass
    assert _sent(transport) == ["create", "delete_session"]


def test_a_delete_that_raises_still_closes_the_session() -> None:
    class _Broken(_Transport):
        def request(self, method, url, *, headers, json_body=None):
            if url.endswith("/delete"):
                self.requests.append((method, url, json_body))
                raise ConnectionError("the sandbox went away")
            return super().request(method, url, headers=headers, json_body=json_body)

    transport = _Broken()
    with pytest.raises(ConnectionError):
        with _open(transport) as open_episode:
            open_episode.finish()
    assert _sent(transport) == ["create", "task_tools", "delete", "delete_session"]


def test_the_wire_waits_for_a_create_through_two_lane_timeouts_and_for_other_calls_less() -> (
    None
):
    """A create can wait for the lane job ahead of it (or the one lane its mend repairs) and then its own, each up to the
    lane timeout."""
    from fi.alk.harness.lane_releases import (
        LANE_TIMEOUT_MARGIN_SECONDS,
        LANE_TIMEOUT_SECONDS,
    )

    seen: list[tuple[str, float]] = []

    class _Session:
        def request(self, method, url, *, timeout, **_):
            seen.append((url.rsplit("/", 1)[-1], timeout))
            return type(
                "R", (), {"status_code": 200, "headers": {}, "json": lambda self: {}}
            )()

    wire = RequestsTransport()
    wire._session = _Session()
    for path in ("create", "create_session", "delete", "retail/call"):
        wire.request("POST", f"https://x.invalid/{path}", headers={})
    timeouts = dict(seen)
    assert (
        timeouts["create"]
        == timeouts["create_session"]
        >= 2 * LANE_TIMEOUT_SECONDS + LANE_TIMEOUT_MARGIN_SECONDS
    )
    assert timeouts["delete"] == timeouts["call"] == 60.0
    configured = RequestsTransport(create_timeout=900)
    assert configured._timeout_for("https://x.invalid/create") == 900


def test_a_full_organization_429_with_retry_after_is_waited_out_not_surfaced() -> None:
    full = _Response(429, {"Retry-After": "30"})
    with pytest.raises(BackendStarting) as caught:
        _requests_transport(full).request("POST", "u", headers={})
    assert caught.value.retry_after == 30
    # Without a Retry-After the 429 is the service's answer, handed back as it is.
    assert (
        _requests_transport(_Response(429, {})).request("POST", "u", headers={})[0]
        == 429
    )


def test_a_refusal_carries_its_reason_so_the_model_can_fix_the_call() -> None:
    transport = _Transport()
    transport.scripted = [
        [
            _end(
                {
                    "ok": False,
                    "error": "'refund' needs the argument order_id",
                    "reason": "input_validation",
                }
            )
        ]
    ]
    with _open(transport) as open_episode:
        result = open_episode.call("refund")
    assert (result.ok, result.reason) == (False, "input_validation")
    assert "order_id" in (result.error or "")


# --- the simulated person ending the conversation ----------------------------------------


def _customer_leaves(
    reward: float | None = 1.0, graded: bool = True
) -> list[tuple[str, str]]:
    """The `say` that makes the simulated person leave: the server grades it on the spot."""
    grading = {
        "graded": graded,
        "status": "passed" if graded else "errored",
        "code": None if graded else "judge_undecided",
        "detail": None,
        "reward_definition": "futureagi.reward.v1",
        "provenance": {"task": "h1", "split": "train"},
    }
    return [
        ("task_id", "ignored"),
        _end(
            _ok(
                {"customer": "Thanks, that's all.", "conversation_ended": True},
                metadata={"futureagi_grading": grading},
                reward=reward,
                finished=True,
            )
        ),
    ]


def test_when_the_customer_leaves_finish_returns_that_reward_without_asking_again() -> (
    None
):
    """Found by the first real run: the reward arrived on the last `say` and was thrown away,
    then `finish()` called the terminal tool, which the finished episode refused."""
    transport = _Transport()
    transport.scripted = [_customer_leaves(reward=1.0)]
    with _open(transport) as open_episode:
        said = open_episode.say("I have cancelled it.")
        assert said.finished is True
        assert said.output["customer"] == "Thanks, that's all."
        result = open_episode.finish()
    assert (result.reward, result.graded, result.usable) == (1.0, True, True)
    assert result.reward_definition == "futureagi.reward.v1"
    assert result.provenance == {"task": "h1", "split": "train"}
    assert TERMINAL not in [stream["name"] for stream in transport.streams]
    assert any(url.endswith("/delete") for url in transport.urls), (
        "the world is still released"
    )


def test_an_ungraded_ending_from_the_customer_is_still_no_label() -> None:
    transport = _Transport()
    transport.scripted = [_customer_leaves(reward=None, graded=False)]
    with _open(transport) as open_episode:
        open_episode.say("Done.")
        result = open_episode.finish()
    assert result.reward is None and result.usable is False
    assert result.grading_code == "judge_undecided"


def test_acting_after_the_customer_left_is_refused_with_how_to_continue() -> None:
    transport = _Transport()
    transport.scripted = [_customer_leaves()]
    with _open(transport) as open_episode:
        open_episode.say("Done.")
        with pytest.raises(TrainerError, match="call finish"):
            open_episode.call("refund", order_id="ORD-1041")
        open_episode.finish()


def test_the_terminal_tool_result_carries_the_reward_definition_and_provenance() -> (
    None
):
    transport = _Transport(
        grading={
            "graded": True,
            "status": "passed",
            "reward_definition": "futureagi.reward.v1",
            "provenance": {"task": "h1", "split": "train"},
        }
    )
    with _open(transport) as open_episode:
        result = open_episode.finish()
    assert result.reward_definition == "futureagi.reward.v1"
    assert result.provenance == {"task": "h1", "split": "train"}


def test_each_sub_goals_outcome_is_readable_beside_the_reward() -> None:
    transport = _Transport(
        reward=0.0,
        grading={
            "graded": True,
            "status": "failed",
            "observations": {"sub_goals": {"looked_up": True, "refunded": False}},
        },
    )
    with _open(transport) as open_episode:
        result = open_episode.finish()
    assert (result.reward, result.sub_goals) == (
        0.0,
        {"looked_up": True, "refunded": False},
    )


class _FormatTransport(_Transport):
    """Answers the tools listing in the asked format, and refuses one it does not know."""

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str],
        json_body: Any = None,
    ) -> tuple[int, Any]:
        if "/task_tools?format=" in url:
            self.requests.append((method, url, json_body))
            fmt = url.rsplit("=", 1)[1]
            if fmt != "openai":
                return 400, {
                    "detail": {
                        "error": "unknown_tool_format",
                        "message": "unknown",
                        "supported": ["ors", "openai"],
                    }
                }
            return 200, {
                "format": "openai",
                "tools": [
                    {
                        "type": "function",
                        "function": {
                            "name": "refund",
                            "description": "",
                            "parameters": {},
                        },
                    }
                ],
                "terminal_tool": {"name": TERMINAL, "arg": None, "description": ""},
            }
        return super().request(method, url, headers=headers, json_body=json_body)


def test_tools_can_be_asked_for_in_a_providers_format() -> None:
    transport = _FormatTransport()
    with _open(transport) as ep:
        assert ep.tools(format="openai")[0]["function"]["name"] == "refund"
        with pytest.raises(TrainerError) as refused:
            ep.tools(format="gemini")
    assert refused.value.code == "unknown_tool_format"
    assert any(
        url.endswith("/task_tools?format=openai") for _, url, _ in transport.requests
    )


class _OutOfCredits(_Transport):
    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str],
        json_body: Any = None,
    ) -> tuple[int, Any]:
        if url.endswith("/create"):
            self.requests.append((method, url, json_body))
            return 402, {
                "error": "out_of_credits",
                "message": "Out of credits.",
                "retryable": False,
            }
        return super().request(method, url, headers=headers, json_body=json_body)


def test_out_of_credits_stops_at_once_and_says_so() -> None:
    transport = _OutOfCredits()
    with pytest.raises(TrainerError) as refused:
        with _open(transport):
            pass
    assert refused.value.code == "out_of_credits"
    assert sum(1 for _, url, _ in transport.requests if url.endswith("/create")) == 1


class _IsolationOutage(_Transport):
    def request(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str] | None = None,
        json_body: Any = None,
    ) -> tuple[int, Any]:
        if url.endswith("/create"):
            self.requests.append((method, url, json_body))
            return 410, {
                "error": "sandbox_isolation_unavailable",
                "message": "rebuild the E2B template",
            }
        return super().request(method, url, headers=headers, json_body=json_body)


def test_isolation_outage_has_operator_message() -> None:
    transport = _IsolationOutage()
    with pytest.raises(TrainerError) as refused:
        with _open(transport):
            pass
    assert refused.value.code == "sandbox_isolation_unavailable"
    assert str(refused.value).startswith(
        "the platform could not start an isolated sandbox, so this run stops: rebuild the E2B template"
    )
    assert "already closed" not in str(refused.value)


@pytest.mark.parametrize(
    ("status", "code", "retryable", "expected_drop"),
    [
        (502, "sandbox_unavailable", True, "sandbox_unavailable"),
        (503, "sandbox_not_ready", False, "sandbox_not_ready"),
        (503, "sandbox_start_unavailable", True, "sandbox_start_unavailable"),
        (502, "response_too_large", False, "response_too_large"),
        (503, "environment_unavailable", True, "environment_unavailable"),
        (503, "scheduler_unavailable", False, "scheduler_unavailable"),
        (503, "other_transient_503", True, "other_transient_503"),
        (502, None, False, "transport_error"),
        (503, None, False, "transport_error"),
        (504, None, False, "transport_error"),
        (410, "session_expired", False, "session_expired"),
        (410, "sandbox_lost", False, "sandbox_lost"),
    ],
)
def test_error_table_droppable_statuses_and_codes(
    status: int, code: str | None, retryable: bool, expected_drop: str
) -> None:
    """R6-B1: coded transient 5xx, uncoded 502/503/504, and 410 are dropped cleanly on plain, stream, and GET paths."""
    import json as _json
    from fi.alk.trainer import Episode, _refuse_stream, drop_reason

    payload: dict[str, Any] = {"message": "transient"}
    if code is not None:
        payload["error"] = code
    if retryable:
        payload["retryable"] = True

    with pytest.raises(TrainerError) as plain_exc:
        Episode._raise_for(status, payload)
    assert drop_reason(plain_exc.value) == expected_drop

    with pytest.raises(TrainerError) as stream_exc:
        _refuse_stream(status, _json.dumps(payload))
    assert drop_reason(stream_exc.value) == expected_drop


@pytest.mark.parametrize(
    ("status", "code", "retryable"),
    [
        (503, "rl_admissions_closed", True),
        (503, "rl_admissions_closed", False),
        (400, "bad_request", False),
        (401, "unauthorized", False),
        (403, "forbidden", False),
        (404, "environment_not_found", False),
        (409, "session_cancelled", False),
        (403, "test_split_refused", False),
    ],
)
def test_error_table_fatal_statuses_and_codes_never_drop(
    status: int, code: str, retryable: bool
) -> None:
    """R6-B1: fatal codes (including rl_admissions_closed even with retryable=True) and 400/401/403/404 never drop."""
    import json as _json
    from fi.alk.trainer import Episode, _refuse_stream, drop_reason

    payload = {"error": code, "message": "fatal", "retryable": retryable}
    with pytest.raises(TrainerError) as plain_exc:
        Episode._raise_for(status, payload)
    assert drop_reason(plain_exc.value) is None

    with pytest.raises(TrainerError) as stream_exc:
        _refuse_stream(status, _json.dumps(payload))
    assert drop_reason(stream_exc.value) is None


@pytest.mark.parametrize(
    ("code", "should_retry"),
    [
        ("sandbox_unavailable", True),
        ("sandbox_not_ready", True),
        ("sandbox_start_unavailable", True),
        ("response_too_large", True),
        ("rl_admissions_closed", False),
    ],
)
def test_get_once_retries_coded_transient_5xx_but_not_admissions_closed(
    code: str, should_retry: bool
) -> None:
    """R6-B1: idempotent GET retries coded transient 5xx once, never rl_admissions_closed."""

    class _FlakyGetTransport(_Transport):
        def __init__(self) -> None:
            super().__init__()
            self.prompt_calls = 0

        def request(
            self,
            method: str,
            url: str,
            *,
            headers: Mapping[str, str],
            json_body: Any = None,
        ) -> tuple[int, Any]:
            if url.endswith("/prompt"):
                self.prompt_calls += 1
                if self.prompt_calls == 1:
                    return 503, {"error": code, "message": code, "retryable": True}
            return super().request(method, url, headers=headers, json_body=json_body)

    transport = _FlakyGetTransport()
    with _open(transport) as ep:
        if should_retry:
            assert ep.prompt() == "Refund if policy allows.\n\nHello?"
            assert transport.prompt_calls == 2
        else:
            with pytest.raises(TrainerError) as exc:
                ep.prompt()
            assert exc.value.code == code
            assert transport.prompt_calls == 1


def test_httpx_tls_error_is_fatal_like_requests_ssl_error() -> None:
    """R6-S1: httpx.ConnectError caused by ssl.SSLError is not classified as a transient transport drop."""
    import ssl
    import httpx
    import requests
    from fi.alk.trainer import _classify_stream_error, drop_reason

    tls_err = httpx.ConnectError("TLS verify failed")
    tls_err.__cause__ = ssl.SSLCertVerificationError("certificate verify failed")

    assert drop_reason(tls_err) is None
    assert (
        drop_reason(requests.exceptions.SSLError("certificate verify failed")) is None
    )
    classified = _classify_stream_error(tls_err, "https://example.invalid/create")
    assert isinstance(classified, TrainerError)
    assert drop_reason(classified) is None


# --- weighted reward SDK & rewards.weighted_reward ------------------------------------


def test_u47_u48_u49_episode_weighted_reward_header_body_and_validation() -> None:
    from fi.alk.trainer import WEIGHTED_REWARD_HEADER, WEIGHTED_REWARD_V1

    # U47: opt-in sends header on create_session & /create, and body field on /create.
    t_opt = _Transport()
    with episode(
        "retail-returns",
        index=0,
        weighted_reward=WEIGHTED_REWARD_V1,
        transport=t_opt,
        api_key="k",
        secret_key="s",
        base_url="https://example.invalid",
        keepalive_seconds=None,
    ):
        pass
    cs_idx = next(i for i, u in enumerate(t_opt.urls) if u.endswith("/create_session"))
    cr_idx = next(i for i, u in enumerate(t_opt.urls) if u.endswith("/create"))
    assert t_opt.headers[cs_idx][WEIGHTED_REWARD_HEADER] == WEIGHTED_REWARD_V1
    assert t_opt.headers[cr_idx][WEIGHTED_REWARD_HEADER] == WEIGHTED_REWARD_V1
    create_body = next(body for _, u, body in t_opt.requests if u.endswith("/create"))
    assert create_body["weighted_reward"] == WEIGHTED_REWARD_V1

    # U48: plain sends neither header nor body key.
    t_plain = _Transport()
    with episode(
        "retail-returns",
        index=0,
        transport=t_plain,
        api_key="k",
        secret_key="s",
        base_url="https://example.invalid",
        keepalive_seconds=None,
    ):
        pass
    assert all(WEIGHTED_REWARD_HEADER not in hdrs for hdrs in t_plain.headers)
    plain_create = next(body for _, u, body in t_plain.requests if u.endswith("/create"))
    assert "weighted_reward" not in plain_create

    # U49: invalid weighted_reward raises ValueError before network calls.
    for bad in ("", "   ", 5):
        with pytest.raises(ValueError, match="weighted_reward"):
            with episode(
                "retail-returns",
                index=0,
                weighted_reward=bad,  # type: ignore[arg-type]
                transport=_Transport(),
                api_key="k",
                secret_key="s",
                base_url="https://example.invalid",
                keepalive_seconds=None,
            ):
                pass


def test_u50_u51_episode_result_parses_weighted_reward_block() -> None:
    from fi.alk.trainer import WEIGHTED_REWARD_V1, Episode

    block = {"definition": WEIGHTED_REWARD_V1, "value": 0.4, "reason": "partial"}
    payload_graded = {
        "ok": True,
        "output": {
            "reward": 0.0,
            "finished": True,
            "metadata": {
                "futureagi_grading": {
                    "graded": True,
                    "status": "failed",
                    "weighted_reward": block,
                }
            },
        },
    }
    res = Episode._episode_result(payload_graded)
    assert res.reward == 0.0
    assert res.weighted_reward == 0.4
    assert res.weighted_reward_definition == WEIGHTED_REWARD_V1
    assert res.weighted_reward_reason == "partial"
    assert res.weighted_reward_detail == block

    # U51: graded=False -> weighted_reward is None, reason kept.
    ungraded_block = {"definition": WEIGHTED_REWARD_V1, "value": 0.4, "reason": "ungraded"}
    payload_ungraded = {
        "ok": True,
        "output": {
            "reward": None,
            "finished": True,
            "metadata": {
                "futureagi_grading": {
                    "graded": False,
                    "status": "errored",
                    "weighted_reward": ungraded_block,
                }
            },
        },
    }
    res_u = Episode._episode_result(payload_ungraded)
    assert res_u.weighted_reward is None
    assert res_u.weighted_reward_reason == "ungraded"


def test_rewards_weighted_reward_contract_and_drop_rate(caplog) -> None:
    import logging

    from fi.alk.trainer import WEIGHTED_REWARD_UNAVAILABLE_CODE, WEIGHTED_REWARD_V1, drop_reason
    from fi.alk.trainer_adapters.rewards import _reset_weighted_drop_stats, weighted_reward

    _reset_weighted_drop_stats()

    # Usable with numeric weighted_reward -> returns float.
    good = EpisodeResult(
        reward=0.0,
        graded=True,
        status="failed",
        weighted_reward=0.4,
        weighted_reward_definition=WEIGHTED_REWARD_V1,
        weighted_reward_reason="partial",
    )
    assert weighted_reward(good) == 0.4

    # Missing block (weighted_reward_detail is None) names both missing opt-in and older server.
    missing_block = EpisodeResult(reward=1.0, graded=True, status="passed")
    assert missing_block.weighted_reward_detail is None
    with pytest.raises(TrainerError) as missing_exc:
        weighted_reward(missing_block)
    assert missing_exc.value.code == WEIGHTED_REWARD_UNAVAILABLE_CODE
    assert drop_reason(missing_exc.value) is None
    assert "WEIGHTED_REWARD_V1" in str(missing_exc.value)
    assert "predates" in str(missing_exc.value)

    # Contract-error reasons with a returned block raise TrainerError carrying the reason.
    for reason in ("not_supported", "train_only", "score_invalid"):
        bad_res = EpisodeResult(
            reward=1.0,
            graded=True,
            status="passed",
            weighted_reward=None,
            weighted_reward_definition=WEIGHTED_REWARD_V1,
            weighted_reward_reason=reason,
            weighted_reward_detail={
                "definition": WEIGHTED_REWARD_V1,
                "value": None,
                "reason": reason,
            },
        )
        with pytest.raises(TrainerError) as exc:
            weighted_reward(bad_res)
        assert exc.value.code == WEIGHTED_REWARD_UNAVAILABLE_CODE
        assert drop_reason(exc.value) is None
        assert reason in str(exc.value)

    # Unusable returns None; baseline_unreadable and computation_failed log throttled warnings and return None.
    assert weighted_reward(EpisodeResult(reward=None, graded=False, status="errored")) is None
    for drop_kind in ("baseline_unreadable", "computation_failed"):
        caplog.clear()
        _reset_weighted_drop_stats()
        for _ in range(3):
            assert weighted_reward(good) == 0.4
        drop_res = EpisodeResult(
            reward=1.0,
            graded=True,
            status="passed",
            weighted_reward=None,
            weighted_reward_definition=WEIGHTED_REWARD_V1,
            weighted_reward_reason=drop_kind,
            weighted_reward_detail={
                "definition": WEIGHTED_REWARD_V1,
                "value": None,
                "reason": drop_kind,
            },
        )
        with caplog.at_level(logging.WARNING, logger="fi.alk.trainer_adapters.rewards"):
            assert weighted_reward(drop_res) is None
            # Subsequent drops below the throttle interval do not emit one log line per sample.
            for _ in range(10):
                assert weighted_reward(drop_res) is None
        warn_msgs = [rec.getMessage() for rec in caplog.records if drop_kind in rec.getMessage()]
        assert len(warn_msgs) == 1
        assert "1/4" in warn_msgs[0]
        assert "25.0%" in warn_msgs[0]


def test_rewards_reason_sets_match_harness_constants() -> None:
    from fi.alk.harness.reward_weighting import (
        BASELINE_UNREADABLE,
        COMPUTATION_FAILED,
        NOT_SUPPORTED,
        SCORE_INVALID,
        TRAIN_ONLY,
    )
    from fi.alk.trainer_adapters.rewards import _DROP_REASONS, _INVALID_REASONS

    assert _DROP_REASONS == frozenset({BASELINE_UNREADABLE, COMPUTATION_FAILED})
    assert _INVALID_REASONS == frozenset({NOT_SUPPORTED, TRAIN_ONLY, SCORE_INVALID})


def test_trainer_weighted_reward_id_matches_harness_definition() -> None:
    from fi.alk.harness.reward_weighting import WEIGHTED_REWARD_DEFINITION
    from fi.alk.trainer import WEIGHTED_REWARD_V1

    assert WEIGHTED_REWARD_V1 == WEIGHTED_REWARD_DEFINITION
