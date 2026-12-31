"""The ORS routes over real HTTP, through FastAPI's test client.

The adapter's own tests prove the protocol mapping; these prove the wiring — status codes,
headers, SSE framing and the 400/404/410 distinctions a client branches on. Together with
`test_rl_end_to_end.py` (SDK against adapter, no HTTP) this closes the loop on both sides of
the transport.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from fi.alk.harness.episode_driver import Episode, PublicTool
from fi.alk.harness.ors_routes import ors_router
from fi.alk.harness.terminal_verdict import Decision, Status
from fi.alk.harness.world_door import Outcome, ToolCall


class _Door:
    def __init__(self) -> None:
        self.calls: list[ToolCall] = []

    def enter(self, call: ToolCall) -> Outcome:
        self.calls.append(call)
        return Outcome(outcome="committed", status=200, result={"refunded": True})


class _Catalogue:
    def published(self):
        return [
            PublicTool("look_up_order", "Find an order", {"type": "object", "properties": {"order_id": {"type": "string"}}}),
            PublicTool("refund", "Refund an order", {"type": "object", "properties": {"order_id": {"type": "string"}}}),
        ]

    def world_action(self, tool: str) -> str:
        return f"orders.{tool}"

    def effect(self, tool: str) -> str:
        return "write" if tool == "refund" else "read"


class _Releases:
    """A sandbox holding one environment with two tasks."""

    HANDLES = ["ORD-1041", "ORD-2298"]

    def __init__(self, decision: Decision | None = None) -> None:
        self.door = _Door()
        self.decision = decision or Decision(status=Status.PASSED)
        self.opened: list[str] = []

    def environments(self):
        return ["retail-returns"]

    def splits(self, environment: str):
        from fi.alk.harness.ors_adapter import Split, SplitType

        return [Split("train", SplitType.TRAIN), Split("test", SplitType.TEST)]

    def tools(self, environment: str):
        return _Catalogue().published()

    def task_handles(self, environment: str, split: str):
        return list(self.HANDLES)

    def open_episode(self, environment, *, split, index, task):
        handle = task if task is not None else self.HANDLES[index]
        if handle not in self.HANDLES:
            raise KeyError(handle)
        self.opened.append(handle)
        return Episode(
            episode_id=f"ep-{handle}",
            prompt=f"The customer asks about {handle}.",
            door=self.door,  # type: ignore[arg-type]
            catalogue=_Catalogue(),
        )

    def grade(self, episode):
        return self.decision


def _client(releases: _Releases) -> TestClient:
    app = FastAPI()
    app.include_router(ors_router(releases))
    return TestClient(app)


def _events(text: str) -> list[tuple[str, str]]:
    """SSE text as (event, raw data) pairs. Data is raw text, not JSON."""
    parsed = []
    for block in text.split("\n\n"):
        if not block.strip("\n"):
            continue
        fields = {}
        for line in block.split("\n"):
            key, _, value = line.partition(": ")
            fields[key] = value
        parsed.append((fields["event"], fields["data"]))
    return parsed


def _result(text: str) -> dict:
    """A `/call` response reassembled the way the reference client does: chunks plus end."""
    events = _events(text)
    return json.loads("".join(data for name, data in events if name in ("chunk", "end")))


def _new_sid(client: TestClient) -> str:
    return _events(client.post("/create_session").text)[0][1]


def _open(client: TestClient, *, task: str = "ORD-1041") -> str:
    sid = _new_sid(client)
    response = client.post(
        "/create",
        json={"env_name": "retail-returns", "task_spec": task},
        headers={"X-Session-ID": sid},
    )
    assert response.status_code == 200, response.text
    return sid


# --- discovery -------------------------------------------------------------------------


def test_environments_and_typed_splits() -> None:
    client = _client(_Releases())
    assert client.get("/list_environments").json() == ["retail-returns"]
    assert client.get("/retail-returns/splits").json() == [
        {"name": "train", "type": "train"},
        {"name": "test", "type": "test"},
    ]


def test_tasks_lists_opaque_handles_for_a_split() -> None:
    client = _client(_Releases())
    body = client.post("/retail-returns/tasks", json={"split": "train"}).json()
    assert body == {"env_name": "retail-returns", "tasks": ["ORD-1041", "ORD-2298"]}


def test_tasks_needs_a_split_the_environment_has() -> None:
    client = _client(_Releases())
    unknown = client.post("/retail-returns/tasks", json={"split": "nope"})
    assert (unknown.status_code, unknown.json()["detail"]) == (400, "Invalid split")
    assert client.post("/retail-returns/tasks", json={}).status_code == 422
    assert client.post("/nope/tasks", json={"split": "train"}).status_code == 404


# --- lifecycle -------------------------------------------------------------------------


def test_a_session_is_minted_then_an_episode_created() -> None:
    releases = _Releases()
    client = _client(releases)
    sid = _open(client)
    assert sid and releases.opened == ["ORD-1041"]


def test_creating_twice_on_one_session_is_a_400() -> None:
    client = _client(_Releases())
    sid = _open(client)
    again = client.post(
        "/create",
        json={"env_name": "retail-returns", "task_spec": "ORD-2298"},
        headers={"X-Session-ID": sid},
    )
    assert again.status_code == 400


def test_both_or_neither_task_form_is_a_400() -> None:
    client = _client(_Releases())
    sid = _new_sid(client)
    for body in [
        {"env_name": "retail-returns"},
        {"env_name": "retail-returns", "task_spec": "ORD-1041", "split": "train", "index": 0},
    ]:
        response = client.post("/create", json=body, headers={"X-Session-ID": sid})
        assert response.status_code == 400, body


def test_an_unknown_handle_is_the_callers_error_not_a_fault() -> None:
    client = _client(_Releases())
    sid = _new_sid(client)
    response = client.post(
        "/create",
        json={"env_name": "retail-returns", "task_spec": "ORD-9999"},
        headers={"X-Session-ID": sid},
    )
    assert response.status_code == 400
    assert "unknown task" in response.json()["detail"]


def test_the_split_and_index_form_is_validated() -> None:
    client = _client(_Releases())
    sid = _new_sid(client)
    headers = {"X-Session-ID": sid}

    def create(**body):
        return client.post("/create", json=body, headers=headers)

    assert create(split="nope", index=0).json()["detail"] == "Invalid split"
    assert create(split="train", index=9).json()["detail"] == "Invalid index"
    assert create(split="train").status_code == 400, "half of the second form"
    assert create(env_name="nope", split="train", index=0).status_code == 404
    # env_name is optional and defaults to the first environment.
    assert create(split="train", index=0).json() == {"sid": sid}


def test_a_second_create_is_refused_before_a_world_is_built() -> None:
    releases = _Releases()
    client = _client(releases)
    sid = _open(client)
    again = client.post(
        "/create", json={"task_spec": "ORD-2298"}, headers={"X-Session-ID": sid}
    )
    assert (again.status_code, again.json()["detail"]) == (400, "Session already exists")
    assert releases.opened == ["ORD-1041"], "the refusal must come before open_episode"


def test_a_missing_header_and_an_unknown_session_differ() -> None:
    client = _client(_Releases())
    assert client.get("/retail-returns/prompt").status_code == 400
    assert (
        client.get("/retail-returns/prompt", headers={"X-Session-ID": "nope"}).status_code == 404
    )


def test_a_deleted_session_is_410_so_a_late_retry_is_not_a_bug() -> None:
    client = _client(_Releases())
    sid = _open(client)
    assert client.post("/delete", headers={"X-Session-ID": sid}).status_code == 200
    assert (
        client.get("/retail-returns/prompt", headers={"X-Session-ID": sid}).status_code == 410
    )


def test_delete_is_quiet_and_idempotent() -> None:
    """The reference client calls /delete in a `finally` and again from dead-session teardown."""
    client = _client(_Releases())
    sid = _open(client)
    headers = {"X-Session-ID": sid}
    assert client.post("/delete", headers=headers).json() == {"sid": sid}
    assert client.post("/delete", headers=headers).json() == {"sid": sid}
    assert client.post("/delete", headers={"X-Session-ID": "never-existed"}).status_code == 200
    assert client.post("/delete").status_code == 400, "no header is still a bad request"


def test_ping_answers_only_for_a_live_session() -> None:
    client = _client(_Releases())
    assert client.post("/ping").status_code == 400
    assert client.post("/ping", headers={"X-Session-ID": "nope"}).status_code == 404
    sid = _new_sid(client)
    assert client.post("/ping", headers={"X-Session-ID": sid}).status_code == 404, "no episode yet"
    client.post("/create", json={"task_spec": "ORD-1041"}, headers={"X-Session-ID": sid})
    assert client.post("/ping", headers={"X-Session-ID": sid}).json() == {"status": "ok"}
    client.post("/delete", headers={"X-Session-ID": sid})
    assert client.post("/ping", headers={"X-Session-ID": sid}).status_code == 404


def test_calling_before_create_is_refused() -> None:
    client = _client(_Releases())
    sid = _new_sid(client)
    response = client.get("/retail-returns/prompt", headers={"X-Session-ID": sid})
    assert response.status_code == 400
    assert "no episode" in response.json()["detail"]


# --- reading and acting ----------------------------------------------------------------


def test_the_prompt_comes_back_as_blocks() -> None:
    client = _client(_Releases())
    sid = _open(client)
    blocks = client.get("/retail-returns/prompt", headers={"X-Session-ID": sid}).json()
    assert blocks[0]["type"] == "text"
    assert "ORD-1041" in blocks[0]["text"]


def test_task_tools_and_tools_agree_and_expose_no_routes() -> None:
    client = _client(_Releases())
    sid = _open(client)
    task_tools = client.get("/retail-returns/task_tools", headers={"X-Session-ID": sid}).json()
    # `/tools` needs no session at all.
    assert client.get("/retail-returns/tools").json() == task_tools
    assert {tool["name"] for tool in task_tools["tools"]} == {"look_up_order", "refund"}
    assert all(set(tool) == {"name", "description", "input_schema"} for tool in task_tools["tools"])
    terminal = task_tools["terminal_tool"]["name"]
    assert terminal not in {tool["name"] for tool in task_tools["tools"]}


def test_tools_come_in_each_providers_format_with_the_terminal_tool_callable() -> None:
    client = _client(_Releases())
    sid = _open(client)
    ors = client.get("/retail-returns/tools").json()
    terminal = ors["terminal_tool"]["name"]
    refund_schema = next(
        tool["input_schema"] for tool in ors["tools"] if tool["name"] == "refund"
    )

    openai = client.get(
        "/retail-returns/task_tools?format=openai", headers={"X-Session-ID": sid}
    ).json()
    assert openai["format"] == "openai" and openai["terminal_tool"]["name"] == terminal
    by_name = {tool["function"]["name"]: tool for tool in openai["tools"]}
    assert set(by_name) == {"look_up_order", "refund", terminal}
    assert by_name["refund"] == {
        "type": "function",
        "function": {
            "name": "refund",
            "description": "Refund an order",
            "parameters": refund_schema,
        },
    }
    assert by_name[terminal]["function"]["parameters"] == {
        "type": "object",
        "properties": {},
    }

    anthropic = client.get("/retail-returns/tools?format=anthropic").json()["tools"]
    assert {tool["name"]: tool["input_schema"] for tool in anthropic}[
        "refund"
    ] == refund_schema
    mcp = client.get("/tools?format=MCP").json()["tools"]
    assert {tool["name"]: tool["inputSchema"] for tool in mcp}[
        "refund"
    ] == refund_schema
    # The default stays the standard's own shape.
    assert client.get("/retail-returns/tools?format=ors").json() == ors


def test_an_unknown_tool_format_is_refused_with_the_supported_ones() -> None:
    response = _client(_Releases()).get("/retail-returns/tools?format=gemini")
    assert response.status_code == 400
    detail = response.json()["detail"]
    assert detail["error"] == "unknown_tool_format"
    assert detail["supported"] == ["ors", "openai", "anthropic", "mcp"]


def test_bare_paths_redirect_to_the_default_environment() -> None:
    """The reference client uses bare paths unless it is told an environment name."""
    client = _client(_Releases())
    assert client.get("/tools").json() == client.get("/retail-returns/tools").json()
    assert client.get("/splits").json() == client.get("/retail-returns/splits").json()
    sid = _open(client)
    response = client.post(
        "/call", json={"name": "refund", "input": {"order_id": "ORD-1041"}},
        headers={"X-Session-ID": sid},
    )
    assert _result(response.text)["ok"] is True


def test_an_action_streams_sse_in_the_specs_order() -> None:
    client = _client(_Releases())
    sid = _open(client)
    response = client.post(
        "/retail-returns/call",
        json={"name": "refund", "input": {"order_id": "ORD-1041"}, "task_id": "t1"},
        headers={"X-Session-ID": sid},
    )
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    events = _events(response.text)
    assert [name for name, _ in events] == ["task_id", "end"]
    assert events[0][1] == "t1", "the task_id event carries the raw id, not JSON"
    assert _result(response.text) == {
        "ok": True,
        "output": {
            "blocks": [{"type": "text", "text": '{"refunded": true}'}],
            "metadata": None,
            "reward": None,
            "finished": False,
        },
    }


def test_resending_an_action_id_replays_rather_than_acting_again() -> None:
    releases = _Releases()
    client = _client(releases)
    sid = _open(client)
    body = {"name": "refund", "input": {"order_id": "ORD-1041"}, "task_id": "t1"}
    headers = {"X-Session-ID": sid}
    first = client.post("/retail-returns/call", json=body, headers=headers).text
    second = client.post("/retail-returns/call", json=body, headers=headers).text
    assert _result(first) == _result(second)
    assert len(releases.door.calls) == 1, "a replay must not reach the world twice"


def test_a_bare_reconnect_to_an_unknown_id_executes_nothing() -> None:
    releases = _Releases()
    client = _client(releases)
    sid = _open(client)
    response = client.post(
        "/retail-returns/call", json={"task_id": "never-issued"}, headers={"X-Session-ID": sid}
    )
    assert _events(response.text) == [("error", "unknown task_id")]
    assert releases.door.calls == []


def test_an_unpublished_tool_is_not_found_and_never_reaches_the_world() -> None:
    releases = _Releases()
    client = _client(releases)
    sid = _open(client)
    response = client.post(
        "/retail-returns/call",
        json={"name": "query", "input": {"sql": "select 1"}, "task_id": "t1"},
        headers={"X-Session-ID": sid},
    )
    body = _result(response.text)
    assert body["ok"] is False and body["reason"] == "not_found"
    assert releases.door.calls == []


def test_calling_before_create_is_refused_before_the_stream_opens() -> None:
    client = _client(_Releases())
    sid = _new_sid(client)
    response = client.post(
        "/retail-returns/call", json={"name": "refund", "input": {}}, headers={"X-Session-ID": sid}
    )
    assert response.status_code == 400 and "no episode" in response.json()["detail"]


# --- finishing -------------------------------------------------------------------------


def _finish(client: TestClient, sid: str, task_id: str | None = None) -> dict:
    """End the episode the way a stock client does: call the advertised terminal tool."""
    headers = {"X-Session-ID": sid}
    name = client.get("/retail-returns/tools").json()["terminal_tool"]["name"]
    body = {"name": name, "input": {}, **({"task_id": task_id} if task_id else {})}
    return _result(client.post("/retail-returns/call", json=body, headers=headers).text)


def test_the_terminal_tool_returns_the_reward_and_what_it_means() -> None:
    client = _client(_Releases())
    sid = _open(client)
    output = _finish(client, sid)["output"]
    assert output["reward"] == 1.0 and output["finished"] is True
    assert output["metadata"]["futureagi_grading"]["graded"] is True


def test_an_ungraded_trial_returns_a_null_reward_over_http() -> None:
    """The contract that must survive serialization: null, never 0."""
    releases = _Releases(
        decision=Decision(
            status=Status.ERRORED, failure_code="judge_undecided", failure_detail="no decision"
        )
    )
    client = _client(releases)
    sid = _open(client)
    output = _finish(client, sid)["output"]
    assert output["reward"] is None
    assert output["metadata"]["futureagi_grading"]["graded"] is False
    assert output["metadata"]["futureagi_grading"]["code"] == "judge_undecided"


def test_a_call_after_the_terminal_tool_is_episode_finished() -> None:
    releases = _Releases()
    client = _client(releases)
    sid = _open(client)
    _finish(client, sid)
    after = client.post(
        "/retail-returns/call",
        json={"name": "refund", "input": {"order_id": "ORD-1041"}},
        headers={"X-Session-ID": sid},
    )
    assert _result(after.text)["reason"] == "episode_finished"
    assert releases.door.calls == []
    assert _finish(client, sid)["reason"] == "episode_finished", "never graded twice"


def test_delete_carries_no_reward() -> None:
    client = _client(_Releases())
    sid = _open(client)
    assert client.post("/delete", headers={"X-Session-ID": sid}).json() == {"sid": sid}


def test_delete_session_forgets_the_id() -> None:
    client = _client(_Releases())
    sid = _open(client)
    client.post("/delete", headers={"X-Session-ID": sid})
    assert client.post("/delete_session", headers={"X-Session-ID": sid}).json() == {"sid": sid}
    # Forgotten rather than remembered-as-deleted, so it now reads as unknown.
    assert (
        client.get("/retail-returns/prompt", headers={"X-Session-ID": sid}).status_code == 404
    )


def test_lazy_corpus_discovery_routes_serve_indexed_handles() -> None:
    """`/num_tasks`, `/task`, `/task_range`, and `/task_groups` serve indexed discovery cleanly."""
    releases = _Releases()
    handles = releases.task_handles("retail-returns", "train")
    client = _client(releases)
    assert client.post("/retail-returns/num_tasks", json={"split": "train"}).json() == {
        "env_name": "retail-returns",
        "split": "train",
        "num_tasks": len(handles),
    }
    assert client.post("/retail-returns/task", json={"split": "train", "index": 1}).json() == {
        "env_name": "retail-returns",
        "split": "train",
        "index": 1,
        "task": handles[1],
    }
    assert client.post(
        "/retail-returns/task_range", json={"split": "train", "start": 0, "end": len(handles)}
    ).json() == {
        "env_name": "retail-returns",
        "split": "train",
        "start": 0,
        "end": len(handles),
        "tasks": handles,
    }
    assert client.post("/retail-returns/task_groups", json={"split": "train"}).json() == {
        "env_name": "retail-returns",
        "split": "train",
        "groups": [{"key": "train", "labels": {}, "start": 0, "count": len(handles)}],
    }


# --- the mount on the sandbox app ------------------------------------------------------


def _sandbox_app(releases: _Releases | None, tmp_path):
    """The real sandbox app factory, so the mount is tested and not just the router."""
    from fi.alk.harness.sandbox_server import create_app

    return create_app(root=tmp_path, releases=releases)


def test_the_trainer_surface_is_absent_unless_the_sandbox_holds_releases(tmp_path) -> None:
    """An ordinary simulation sandbox must expose no trainer routes at all."""
    app = _sandbox_app(None, tmp_path)
    with pytest.raises(Exception):
        # `url_path_for` is FastAPI's own lookup, and raises when a route name is unknown;
        # walking `app.routes` would miss an included router, which is exactly what is mounted.
        app.url_path_for("create_session")
    assert app.url_path_for("health") == "/health", "the sandbox's own routes are untouched"


def test_the_trainer_surface_appears_when_releases_are_held(tmp_path) -> None:
    app = _sandbox_app(_Releases(), tmp_path)
    assert app.url_path_for("create_session") == "/create_session"
    assert app.url_path_for("create") == "/create"
    assert app.url_path_for("delete") == "/delete"
    assert app.url_path_for("call", environment="retail-returns") == "/retail-returns/call"
    assert app.url_path_for("health") == "/health"


# --- the customer ending the conversation ------------------------------------------------


class _LeavingCustomer:
    """Opens, then leaves on its first reply with the end marker it was given."""

    def __init__(self, marker: str) -> None:
        self.marker = marker
        self.closed = 0

    def opening(self) -> str:
        return "Hi, I want to return ORD-1041."

    def reply(self, agent_text: str) -> str:
        return f"Thanks, that's all I needed. {self.marker}"

    def close(self) -> None:
        self.closed += 1


class _SpeakingCatalogue(_Catalogue):
    def published(self):
        return [*super().published(), PublicTool("say", "Speak to the customer", {"type": "object", "properties": {"message": {"type": "string"}}})]

    def effect(self, tool: str) -> str:
        return "read" if tool == "say" else super().effect(tool)


class _ReleasesWithCustomer(_Releases):
    def __init__(self, marker: str, decision: Decision | None = None) -> None:
        super().__init__(decision)
        self.customer = _LeavingCustomer(marker)

    def tools(self, environment: str):
        return _SpeakingCatalogue().published()

    def open_episode(self, environment, *, split, index, task):
        return Episode(
            episode_id="ep-customer",
            prompt="Help the customer with their return.",
            door=self.door,  # type: ignore[arg-type]
            catalogue=_SpeakingCatalogue(),
            customer=self.customer,
        )


def _say(client: TestClient, sid: str, message: str) -> dict:
    response = client.post(
        "/retail-returns/call",
        json={"name": "say", "input": {"message": message}},
        headers={"X-Session-ID": sid},
    )
    return _result(response.text)


@pytest.mark.parametrize("marker", ["[DONE]", "[STUCK]"])
def test_the_customer_leaving_finishes_the_episode_with_its_reward(marker: str) -> None:
    """The line that ends the conversation carries the reward, as a stock client expects."""
    releases = _ReleasesWithCustomer(marker)
    client = _client(releases)
    sid = _open(client)
    body = _say(client, sid, "I have refunded ORD-1041.")
    assert body["ok"] is True
    output = body["output"]
    assert output["finished"] is True
    assert output["reward"] == 1.0
    assert output["metadata"]["futureagi_grading"]["graded"] is True
    said = json.loads(output["blocks"][0]["text"])
    assert said["customer"] == "Thanks, that's all I needed."
    assert marker not in output["blocks"][0]["text"]
    assert releases.customer.closed == 1


@pytest.mark.parametrize("marker", ["[DONE]", "[STUCK]"])
def test_after_the_customer_leaves_a_call_is_finished_without_saying_how_they_left(
    marker: str,
) -> None:
    """Satisfied or given up is grader-side evidence; the trainer gets the reward, not the mood."""
    client = _client(_ReleasesWithCustomer(marker))
    sid = _open(client)
    _say(client, sid, "I have refunded ORD-1041.")
    later = _say(client, sid, "Anything else?")
    assert later == {"ok": False, "error": later["error"], "reason": "episode_finished"}
    for leak in ("customer_done", "customer_gave_up", "gave_up", "done"):
        assert leak not in later["error"].lower()


def test_running_out_of_turns_finishes_the_episode_with_its_reward() -> None:
    class _OneTurn(_ReleasesWithCustomer):
        def open_episode(self, environment, *, split, index, task):
            opened = super().open_episode(environment, split=split, index=index, task=task)
            opened.turn_limit = 1
            return opened

    client = _client(_OneTurn(marker=""))  # a customer who never leaves on their own
    sid = _open(client)
    output = _say(client, sid, "Let me check that for you.")["output"]
    assert (output["finished"], output["reward"]) == (True, 1.0)


def test_the_customer_leaving_an_ungraded_trial_still_yields_null() -> None:
    releases = _ReleasesWithCustomer(
        "[DONE]",
        Decision(status=Status.ERRORED, failure_code="judge_undecided", failure_detail="x"),
    )
    client = _client(releases)
    sid = _open(client)
    output = _say(client, sid, "Done.")["output"]
    assert output["finished"] is True
    assert output["reward"] is None
    assert output["metadata"]["futureagi_grading"]["graded"] is False


# --- which rules scored a reward ---------------------------------------------------------


def test_every_reward_names_the_definition_that_scored_it() -> None:
    """T32: a reward is comparable to another only under the same rules, so it says which."""
    from fi.alk.harness.terminal_verdict import REWARD_DEFINITION

    for decision in (
        Decision(status=Status.PASSED),
        Decision(status=Status.ERRORED, failure_code="judge_undecided", failure_detail="x"),
    ):
        client = _client(_Releases(decision))
        grading = _finish(client, _open(client))["output"]["metadata"]["futureagi_grading"]
        assert grading["reward_definition"] == REWARD_DEFINITION
        assert "provenance" not in grading, "absent unless the grader knows what it scored"


def test_a_grader_that_knows_what_it_scored_says_so() -> None:
    provenance = {
        "environment": {"name": "retail-returns", "digest": "sha256:" + "a" * 64},
        "suite": {"name": "retail-returns", "digest": "sha256:" + "b" * 64},
        "task": "ORD-1041",
        "split": "train",
    }
    client = _client(_Releases(Decision(status=Status.PASSED, provenance=provenance)))
    grading = _finish(client, _open(client))["output"]["metadata"]["futureagi_grading"]
    assert grading["provenance"] == provenance


def test_task_tools_names_the_speech_tool_in_every_format() -> None:
    """A trainer finds the tool it speaks to the person through without guessing from names."""
    client = _client(_ReleasesWithCustomer("[DONE]"))
    sid = _open(client)
    headers = {"X-Session-ID": sid}
    for fmt in ("openai", "anthropic", "mcp"):
        listing = client.get(f"/retail-returns/task_tools?format={fmt}", headers=headers).json()
        assert listing["speech_tool"] == {"name": "say"}, fmt
    # The standard's own shape is checked strictly by the reference client, so it stays as it is.
    assert "speech_tool" not in client.get("/retail-returns/task_tools", headers=headers).json()
    assert "speech_tool" not in client.get("/retail-returns/tools?format=openai").json(), "no episode, not known"
    quiet = _client(_Releases())
    listing = quiet.get(
        "/retail-returns/task_tools?format=openai", headers={"X-Session-ID": _open(quiet)}
    ).json()
    assert listing["speech_tool"] is None


def test_the_speech_tool_is_renamed_as_its_provider_name() -> None:
    from fi.alk.harness import ors_adapter

    tools = [PublicTool("crm.say to", "Speak", {"type": "object", "properties": {}})]
    listing = ors_adapter.tools_response(tools, "openai", speech_tool="crm.say to")
    names = {tool["function"]["name"] for tool in listing["tools"]}
    assert listing["speech_tool"]["name"] in names and listing["speech_tool"]["name"] != "crm.say to"


def test_episode_log_returns_door_rows_and_terminal_call_omits_reasons() -> None:
    class _FakeLog:
        def rows(self) -> list[dict[str, Any]]:
            return [{"tool": "refund", "ok": True, "outcome": "committed"}]

    class _DoorWithLog:
        log = _FakeLog()
        sub_goal_reasons = {"rule_a": "wrong amount"}

    class _ReleasesWithLog(_Releases):
        def open_episode(self, environment, *, split, index, task):
            opened = super().open_episode(environment, split=split, index=index, task=task)
            opened.door = _DoorWithLog()
            return opened

    client = _client(_ReleasesWithLog(Decision(status=Status.FAILED, sub_goals={"rule_a": False})))
    assert client.get("/episode_log").status_code == 400
    assert client.get("/episode_log", headers={"X-Session-ID": "missing"}).status_code == 404

    sid = _open(client)
    finished = _finish(client, sid)
    observations = finished["output"]["metadata"]["futureagi_grading"]["observations"]
    assert "sub_goal_reasons" not in observations

    log_resp = client.get("/episode_log", headers={"X-Session-ID": sid})
    assert log_resp.status_code == 200
    assert log_resp.json() == {
        "rows": [{"tool": "refund", "ok": True, "outcome": "committed"}],
        "sub_goal_reasons": {"rule_a": "wrong amount"},
    }


def test_episode_log_survives_delete_after_terminal_call() -> None:
    """`/episode_log` serves the snapshotted rows and reasons after `/delete`, until `/delete_session`."""

    class _FakeLog:
        def __init__(self) -> None:
            self._rows = [{"tool": "refund", "ok": True, "outcome": "committed"}]

        def rows(self) -> list[dict[str, Any]]:
            return list(self._rows)

    class _DoorWithLog:
        def __init__(self) -> None:
            self.log = _FakeLog()
            self.sub_goal_reasons = {"rule_a": "wrong amount"}

    class _ReleasesWithLog(_Releases):
        def open_episode(self, environment, *, split, index, task):
            opened = super().open_episode(environment, split=split, index=index, task=task)
            opened.door = _DoorWithLog()
            return opened

    client = _client(_ReleasesWithLog(Decision(status=Status.FAILED, sub_goals={"rule_a": False})))

    # 1. Terminal call -> /delete -> /episode_log still returns 200 with snapshot.
    sid = _open(client)
    _finish(client, sid)
    assert client.post("/delete", headers={"X-Session-ID": sid}).status_code == 200
    log_resp = client.get("/episode_log", headers={"X-Session-ID": sid})
    assert log_resp.status_code == 200
    assert log_resp.json() == {
        "rows": [{"tool": "refund", "ok": True, "outcome": "committed"}],
        "sub_goal_reasons": {"rule_a": "wrong amount"},
    }

    # 2. /delete_session forgets the session -> /episode_log returns 404.
    assert client.post("/delete_session", headers={"X-Session-ID": sid}).status_code == 200
    assert client.get("/episode_log", headers={"X-Session-ID": sid}).status_code == 404

    # 3. /delete before any terminal grade still returns 404 on /episode_log.
    ungraded_sid = _open(client)
    assert client.post("/delete", headers={"X-Session-ID": ungraded_sid}).status_code == 200
    assert client.get("/episode_log", headers={"X-Session-ID": ungraded_sid}).status_code == 404


def test_slow_episode_log_does_not_block_concurrent_requests() -> None:
    """Blocking I/O inside episode_log must run off the event loop so sibling routes do not stall."""
    import asyncio
    import threading
    import httpx

    entered_log = threading.Event()
    ping_finished = threading.Event()

    class _SlowLog:
        def rows(self) -> list[dict[str, Any]]:
            entered_log.set()
            assert ping_finished.wait(timeout=2.0), "episode_log blocked the event loop"
            return [{"tool": "refund", "ok": True}]

    class _DoorWithSlowLog:
        log = _SlowLog()
        sub_goal_reasons = None

    class _ReleasesWithSlowLog(_Releases):
        def open_episode(self, environment, *, split, index, task):
            opened = super().open_episode(environment, split=split, index=index, task=task)
            opened.door = _DoorWithSlowLog()
            return opened

    app = FastAPI()
    app.include_router(ors_router(_ReleasesWithSlowLog()))

    async def _run() -> None:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as async_client:
            events_text = (await async_client.post("/create_session")).text
            sid = _events(events_text)[0][1]
            create_resp = await async_client.post(
                "/create",
                json={"env_name": "retail-returns", "task_spec": "ORD-1041"},
                headers={"X-Session-ID": sid},
            )
            assert create_resp.status_code == 200

            async def _fetch_log() -> httpx.Response:
                return await async_client.get("/episode_log", headers={"X-Session-ID": sid})

            async def _ping_while_blocked() -> httpx.Response:
                while not entered_log.is_set():
                    await asyncio.sleep(0.01)
                resp = await async_client.post("/ping", headers={"X-Session-ID": sid})
                ping_finished.set()
                return resp

            log_resp, ping_resp = await asyncio.gather(_fetch_log(), _ping_while_blocked())
            assert log_resp.status_code == 200
            assert log_resp.json() == {"rows": [{"tool": "refund", "ok": True}]}
            assert ping_resp.status_code == 200
            assert ping_resp.json() == {"status": "ok"}

    asyncio.run(_run())


def test_terminal_call_succeeds_and_keeps_reward_when_episode_log_read_fails(caplog) -> None:
    """A failing log read in `_finish` must not fail the terminal call or drop the reward."""
    import logging

    class _BrokenLog:
        def rows(self) -> list[dict[str, Any]]:
            raise RuntimeError("pg read failed")

    class _DoorWithBrokenLog:
        log = _BrokenLog()
        sub_goal_reasons = {"rule_a": "missed step"}

    class _ReleasesWithBrokenLog(_Releases):
        def open_episode(self, environment, *, split, index, task):
            opened = super().open_episode(environment, split=split, index=index, task=task)
            opened.door = _DoorWithBrokenLog()
            return opened

    client = _client(_ReleasesWithBrokenLog(Decision(status=Status.PASSED)))
    sid = _open(client)
    with caplog.at_level(logging.ERROR):
        finished = _finish(client, sid)

    assert finished["output"]["finished"] is True
    assert finished["output"]["reward"] == 1.0
    assert any("failed to snapshot episode log" in rec.message for rec in caplog.records)

    log_resp = client.get("/episode_log", headers={"X-Session-ID": sid})
    assert log_resp.status_code == 200
    assert log_resp.json() == {"rows": [], "sub_goal_reasons": {"rule_a": "missed step"}}


def test_fork_clears_episode_log_snapshot_so_forked_session_does_not_serve_parent_log() -> None:
    """Forking a finished session clears the frozen snapshot so `/episode_log` reflects the new branch."""

    class _BranchLog:
        def __init__(self) -> None:
            self._rows = [{"tool": "parent_action", "ok": True}]

        def rows(self) -> list[dict[str, Any]]:
            return list(self._rows)

    class _BranchDoor:
        def __init__(self) -> None:
            self.log = _BranchLog()
            self.sub_goal_reasons = {"rule_a": "parent reason"}

    class _ForkableEpisode(Episode):
        def checkpoint(self, *, label: str = "") -> dict[str, Any]:
            return {"checkpoint_id": "ckpt-1", "label": label}

        def fork(self, checkpoint_id: str) -> dict[str, Any]:
            if checkpoint_id != "ckpt-1":
                raise KeyError(checkpoint_id)
            self.door.log._rows = [{"tool": "forked_action", "ok": True}]
            self.door.sub_goal_reasons = None
            return {"checkpoint_id": checkpoint_id, "step_count": 0}

    class _ForkableReleases(_Releases):
        def open_episode(self, environment, *, split, index, task):
            opened = super().open_episode(environment, split=split, index=index, task=task)
            opened.__class__ = _ForkableEpisode
            opened.door = _BranchDoor()
            return opened

    client = _client(_ForkableReleases(Decision(status=Status.FAILED, sub_goals={"rule_a": False})))
    sid = _open(client)
    ckpt = client.post("/retail-returns/checkpoint", json={"label": "start"}, headers={"X-Session-ID": sid})
    assert ckpt.status_code == 200

    _finish(client, sid)
    parent_log = client.get("/episode_log", headers={"X-Session-ID": sid})
    assert parent_log.status_code == 200
    assert parent_log.json() == {
        "rows": [{"tool": "parent_action", "ok": True}],
        "sub_goal_reasons": {"rule_a": "parent reason"},
    }

    forked = client.post(
        "/retail-returns/fork",
        json={"checkpoint_id": "ckpt-1"},
        headers={"X-Session-ID": sid},
    )
    assert forked.status_code == 200

    forked_log = client.get("/episode_log", headers={"X-Session-ID": sid})
    assert forked_log.status_code == 200
    assert forked_log.json() == {"rows": [{"tool": "forked_action", "ok": True}]}


def test_fork_clears_trial_door_episode_log_snapshot_so_forked_session_reads_new_log() -> None:
    """Forking a finished session also clears `door.episode_log_snapshot` on trial doors."""

    class _BranchLog:
        def __init__(self) -> None:
            self._rows = [{"tool": "parent_action", "ok": True}]

        def rows(self) -> list[dict[str, Any]]:
            return list(self._rows)

    class _TrialDoor:
        def __init__(self) -> None:
            self.log = _BranchLog()
            self.sub_goal_reasons: dict[str, str] | None = {"rule_a": "parent reason"}
            self.episode_log_snapshot: dict[str, Any] | None = None

    class _ForkableTrialEpisode(Episode):
        def checkpoint(self, *, label: str = "") -> dict[str, Any]:
            return {"checkpoint_id": "ckpt-1", "label": label}

        def fork(self, checkpoint_id: str) -> dict[str, Any]:
            if checkpoint_id != "ckpt-1":
                raise KeyError(checkpoint_id)
            self.door.log._rows = [{"tool": "forked_action", "ok": True}]
            self.door.sub_goal_reasons = None
            return {"checkpoint_id": checkpoint_id, "step_count": 0}

    class _ForkableTrialReleases(_Releases):
        def __init__(self, decision: Decision | None = None) -> None:
            super().__init__(decision)
            self.trial_door = _TrialDoor()

        def open_episode(self, environment, *, split, index, task):
            opened = super().open_episode(environment, split=split, index=index, task=task)
            opened.__class__ = _ForkableTrialEpisode
            opened.door = self.trial_door
            return opened

        def grade(self, episode):
            episode.door.episode_log_snapshot = {
                "rows": episode.door.log.rows(),
                "sub_goal_reasons": dict(episode.door.sub_goal_reasons or {}),
            }
            return self.decision

    releases = _ForkableTrialReleases(Decision(status=Status.FAILED, sub_goals={"rule_a": False}))
    client = _client(releases)
    sid = _open(client)
    ckpt = client.post("/retail-returns/checkpoint", json={"label": "start"}, headers={"X-Session-ID": sid})
    assert ckpt.status_code == 200

    _finish(client, sid)
    assert releases.trial_door.episode_log_snapshot == {
        "rows": [{"tool": "parent_action", "ok": True}],
        "sub_goal_reasons": {"rule_a": "parent reason"},
    }

    forked = client.post(
        "/retail-returns/fork",
        json={"checkpoint_id": "ckpt-1"},
        headers={"X-Session-ID": sid},
    )
    assert forked.status_code == 200
    assert releases.trial_door.episode_log_snapshot is None

    forked_log = client.get("/episode_log", headers={"X-Session-ID": sid})
    assert forked_log.status_code == 200
    assert forked_log.json() == {"rows": [{"tool": "forked_action", "ok": True}]}


# --- weighted reward routes (U39-U43, U45-U46) ----------------------------------------


class _ArmableReleases(_Releases):
    def __init__(self, decision: Decision | None = None) -> None:
        super().__init__(decision)
        self.armed: list[Episode] = []

    def arm_weighted_reward(self, episode: Episode) -> None:
        self.armed.append(episode)


def _call_terminal(client: TestClient, sid: str, *, task_id: str | None = None) -> dict:
    payload: dict[str, Any] = {"name": "end_conversation", "input": {}}
    if task_id is not None:
        payload["task_id"] = task_id
    resp = client.post("/retail-returns/call", json=payload, headers={"X-Session-ID": sid})
    assert resp.status_code == 200, resp.text
    return _result(resp.text)


def test_task_tools_serves_the_agent_brief_in_provider_shapes_only() -> None:
    from types import SimpleNamespace

    from fi.alk.harness.bundle_releases import Served
    from fi.alk.harness.sandbox_server import _ServedReleases

    said = "You are the returns desk. It is Monday 26 October 2026."

    class _Briefed(_Releases):
        def agent_brief(self, environment: str, episode: Any = None) -> str:
            # The route hands over the session's own episode, whose world dates the brief.
            assert isinstance(episode, Episode)
            return said

    class _BuiltOnly(_Releases):
        """As `LaneReleases` serves a built environment: `Served.agent_brief` over a release with no brief at all."""

        _releases = {"retail-returns": SimpleNamespace(name="retail-returns")}
        agent_brief = Served.agent_brief
        _release = Served._release

    class _InSandbox(_Releases):
        """As a hosted sandbox serves: every call goes through `_ServedReleases`, which forwards by name."""

        def __init__(self, loaded) -> None:
            super().__init__()
            self._wrapper = _ServedReleases()
            self._wrapper._loaded = loaded

        def agent_brief(self, environment: str, episode: Any = None) -> str:
            return self._wrapper.agent_brief(environment, episode)

    cases = (
        (_Briefed(), said),
        (_Releases(), None),
        (_BuiltOnly(), None),
        (_InSandbox(_Briefed()), said),
        (_InSandbox(_Releases()), None),
    )
    for releases, expected in cases:
        client = _client(releases)
        sid = _open(client)
        resp = client.get("/retail-returns/task_tools?format=openai", headers={"X-Session-ID": sid})
        assert resp.status_code == 200, resp.text
        assert resp.json().get("agent_brief") == expected
        for shape in ("anthropic", "mcp", "OpenAI"):
            other = client.get(f"/retail-returns/task_tools?format={shape}", headers={"X-Session-ID": sid})
            assert other.json().get("agent_brief") == expected, shape
        # The plain ORS shape is the standard's own and never carries it.
        plain = client.get("/retail-returns/task_tools", headers={"X-Session-ID": sid}).json()
        assert "agent_brief" not in plain


def test_u39_create_unknown_weighted_reward_refused_before_open() -> None:
    releases = _ArmableReleases()
    client = _client(releases)
    sid = _new_sid(client)
    resp = client.post(
        "/create",
        json={"env_name": "retail-returns", "task_spec": "ORD-1041", "weighted_reward": "unknown.v9"},
        headers={"X-Session-ID": sid},
    )
    assert resp.status_code == 400
    assert resp.json()["detail"].startswith("weighted_reward_invalid")
    assert releases.opened == []
    assert releases.armed == []


def test_u40_create_without_weighted_reward_omits_block() -> None:
    releases = _ArmableReleases(Decision(Status.PASSED))
    client = _client(releases)
    sid = _open(client)
    out = _call_terminal(client, sid)["output"]
    assert out["reward"] == 1.0
    assert "weighted_reward" not in out["metadata"]["futureagi_grading"]
    assert releases.armed == []


def test_u41_create_with_weighted_reward_arms_and_returns_block() -> None:
    from fi.alk.harness.reward_weighting import WEIGHTED_REWARD_DEFINITION

    block = {"definition": WEIGHTED_REWARD_DEFINITION, "value": 0.4, "reason": "partial"}
    releases = _ArmableReleases(Decision(Status.FAILED, weighted=block))
    client = _client(releases)
    sid = _new_sid(client)
    resp = client.post(
        "/create",
        json={
            "env_name": "retail-returns",
            "task_spec": "ORD-1041",
            "weighted_reward": WEIGHTED_REWARD_DEFINITION,
        },
        headers={"X-Session-ID": sid},
    )
    assert resp.status_code == 200, resp.text
    assert len(releases.armed) == 1
    out = _call_terminal(client, sid)["output"]
    assert out["reward"] == 0.0
    assert out["metadata"]["futureagi_grading"]["weighted_reward"]["value"] == 0.4


def test_u42_terminal_call_replay_identical_weighted_block() -> None:
    from fi.alk.harness.reward_weighting import WEIGHTED_REWARD_DEFINITION

    block = {"definition": WEIGHTED_REWARD_DEFINITION, "value": 0.4, "reason": "partial"}
    releases = _ArmableReleases(Decision(Status.FAILED, weighted=block))
    client = _client(releases)
    sid = _new_sid(client)
    resp = client.post(
        "/create",
        json={
            "env_name": "retail-returns",
            "task_spec": "ORD-1041",
            "weighted_reward": WEIGHTED_REWARD_DEFINITION,
        },
        headers={"X-Session-ID": sid},
    )
    assert resp.status_code == 200
    first = _call_terminal(client, sid, task_id="term-1")
    second = _call_terminal(client, sid, task_id="term-1")
    assert first == second
    assert first["output"]["metadata"]["futureagi_grading"]["weighted_reward"] == block


def test_u43_batch_create_good_and_unknown_weighted_reward() -> None:
    from fi.alk.harness.reward_weighting import WEIGHTED_REWARD_DEFINITION

    releases = _ArmableReleases()
    client = _client(releases)
    resp = client.post(
        "/batch/create",
        json={
            "items": [
                {
                    "env_name": "retail-returns",
                    "task_spec": "ORD-1041",
                    "weighted_reward": WEIGHTED_REWARD_DEFINITION,
                },
                {
                    "env_name": "retail-returns",
                    "task_spec": "ORD-2298",
                    "weighted_reward": "bad.v9",
                },
            ]
        },
    )
    assert resp.status_code == 200, resp.text
    results = resp.json()["results"]
    assert results[0]["ok"] is True
    assert results[1]["ok"] is False
    assert "weighted_reward_invalid" in results[1]["error"]
    assert len(releases.armed) == 1


def test_u45_releases_without_arm_weighted_reward_returns_not_supported() -> None:
    from fi.alk.harness.reward_weighting import NOT_SUPPORTED, WEIGHTED_REWARD_DEFINITION, no_value

    releases = _Releases(Decision(Status.PASSED))
    assert not hasattr(releases, "arm_weighted_reward")
    client = _client(releases)
    sid = _new_sid(client)
    resp = client.post(
        "/create",
        json={
            "env_name": "retail-returns",
            "task_spec": "ORD-1041",
            "weighted_reward": WEIGHTED_REWARD_DEFINITION,
        },
        headers={"X-Session-ID": sid},
    )
    assert resp.status_code == 200
    out = _call_terminal(client, sid)["output"]
    assert out["metadata"]["futureagi_grading"]["weighted_reward"] == no_value(NOT_SUPPORTED)


def test_u46_refused_create_leaves_session_weighted_reward_none(monkeypatch) -> None:
    from fi.alk.harness import ors_adapter
    from fi.alk.harness.ors_adapter import OrsError, SessionStore
    from fi.alk.harness.reward_weighting import WEIGHTED_REWARD_DEFINITION

    store = SessionStore()
    releases = _ArmableReleases()
    app = FastAPI()
    app.include_router(ors_router(releases, store=store))
    client = TestClient(app)

    def refuse_create(session, episode):
        episode.close()
        raise OrsError(409, "refused", code="episode_already_created")

    monkeypatch.setattr(ors_adapter, "create_episode", refuse_create)
    sid = _new_sid(client)
    resp = client.post(
        "/create",
        json={
            "env_name": "retail-returns",
            "task_spec": "ORD-1041",
            "weighted_reward": WEIGHTED_REWARD_DEFINITION,
        },
        headers={"X-Session-ID": sid},
    )
    assert resp.status_code == 409
    assert store.get(sid).weighted_reward is None
