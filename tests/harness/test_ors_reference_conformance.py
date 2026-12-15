"""Our ORS routes, driven the way a stock Open Reward Standard client drives them.

The reference implementation (`openreward` 0.1.170) is not a dependency and is never imported.
The models below are copied from its `environments/types.py`, read as source, with
`extra="forbid"` intact. The stock client's SSE parsing and its normal flow are reproduced from
`api/_session/http.py` and `api/environments/client.py`. Every response our app gives is
validated against those models, so a field renamed, added or dropped on our side fails here
instead of on a trainer's first call. `ORS_CONFORMANCE.md` records the comparison.

Our two deliberate extensions are tested last and named as such.
"""

from __future__ import annotations

import json
from typing import Any, Literal, Mapping, Optional, Sequence, Union

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel, Field, RootModel, TypeAdapter, model_validator
from typing_extensions import TypeAliasType

from fi.alk.harness.episode_driver import Episode, PublicTool
from fi.alk.harness.ors_adapter import CHUNK_BYTES, Split, SplitType
from fi.alk.harness.ors_routes import ors_router
from fi.alk.harness.terminal_verdict import Decision, Status
from fi.alk.harness.world_door import Outcome, ToolCall as DoorCall

# --- the reference's models, mirrored from environments/types.py ------------------------

JSONValue = TypeAliasType(
    "JSONValue", Union[Mapping[str, Any], Sequence[Any], str, int, float, bool, None]
)
JSONObject = Mapping[str, JSONValue]


class TextBlock(BaseModel, extra="forbid"):
    text: str
    detail: Optional[JSONObject] = None
    type: Literal["text"] = "text"


class ImageBlock(BaseModel, extra="forbid"):
    data: str
    mimeType: str
    detail: Optional[JSONObject] = None
    type: Literal["image"] = "image"


Blocks = TypeAliasType("Blocks", Sequence[Union[TextBlock, ImageBlock]])


class ToolOutput(BaseModel, extra="forbid"):
    blocks: Blocks
    metadata: Optional[JSONObject] = None
    reward: Optional[float] = None
    finished: bool = False


class RunToolSuccess(BaseModel, extra="forbid"):
    ok: Literal[True] = True
    output: ToolOutput


RunToolErrorReason = Literal["not_found", "name_collision", "input_validation", "episode_finished"]


class RunToolError(BaseModel, extra="forbid"):
    ok: Literal[False] = False
    error: str
    reason: Optional[RunToolErrorReason] = None


class RunToolOutput(RootModel[Union[RunToolSuccess, RunToolError]]):
    root: Union[RunToolSuccess, RunToolError] = Field(discriminator="ok")


class ToolSpec(BaseModel, extra="forbid"):
    name: str
    description: str
    input_schema: Optional[JSONObject]


class TerminalToolSpec(BaseModel, extra="forbid"):
    name: str
    arg: Optional[str] = None
    description: str = ""


class ListToolsOutput(BaseModel, extra="forbid"):
    tools: list[ToolSpec]
    terminal_tool: Optional[TerminalToolSpec] = None
    supports_score_group: Optional[bool] = None
    message_block_types: Optional[list[str]] = None


class ToolCallRequest(BaseModel, extra="forbid"):  # the reference's `ToolCall`
    name: str
    input: JSONObject
    task_id: Optional[str] = None


class CreateSession(BaseModel, extra="forbid"):
    env_name: Optional[str] = None
    task_spec: Optional[JSONObject] = None
    split: Optional[str] = None
    index: Optional[int] = None
    toolset_name: Optional[str] = None

    @model_validator(mode="after")
    def check_task_source(self) -> "CreateSession":
        has_spec = self.task_spec is not None
        has_index = self.split is not None and self.index is not None
        if has_spec == has_index:
            raise ValueError("Provide either task_spec or both split and index, not both/neither")
        if (self.split is None) != (self.index is None):
            raise ValueError("split and index must both be provided together")
        return self


class ListTasks(BaseModel, extra="forbid"):
    split: str


class RefSplit(BaseModel, extra="forbid"):
    name: str
    type: Literal["train", "validation", "test"]


# --- a stock client's view of the wire --------------------------------------------------


def parse_sse(text: str) -> list[tuple[str, str]]:
    """`_parse_sse_events` from the reference client, verbatim in behaviour.

    Note `value.lstrip()`: it strips *all* leading whitespace from every data line, which is why
    our chunk boundaries never fall before a space.
    """
    events: list[tuple[str, str]] = []
    event = None
    data_lines: list[str] = []
    for raw_line in text.splitlines(keepends=True):
        line = raw_line.rstrip("\r\n")
        if not line:
            if event:
                events.append((event, "\n".join(data_lines)))
            event = None
            data_lines = []
            continue
        if line.startswith(":"):
            continue
        field, value = line.split(":", 1)
        value = value.lstrip()
        if field == "event":
            event = value
        elif field == "data":
            data_lines.append(value)
    return events


class SSEError(RuntimeError):
    pass


def resume(events: list[tuple[str, str]]) -> tuple[str | None, Any]:
    """`resumable_sse`'s fold over one response: the task_id seen, and the reassembled JSON."""
    task_id: str | None = None
    chunks: list[str] = []
    for event, data in events:
        if event == "task_id":
            task_id = data.strip()
        elif event == "chunk":
            chunks.append(data)
        elif event == "end":
            chunks.append(data)
            joined = "".join(chunks)
            return task_id, json.loads(joined) if joined else None
        elif event == "error":
            raise SSEError(data or "Unknown SSE error")
    raise AssertionError("stream ended unexpectedly")


class ToolCallError(RuntimeError):
    def __init__(self, reason: str | None, detail: str) -> None:
        super().__init__(detail)
        self.reason = reason


class StockClient:
    """The reference client's normal flow, against our app."""

    def __init__(self, http: TestClient) -> None:
        self.http = http
        self.sid: str | None = None
        self.terminal: TerminalToolSpec | None = None

    def headers(self, **extra: str) -> dict[str, str]:
        base = {"X-API-Key": "k"}
        if self.sid:
            base["X-Session-ID"] = self.sid
        return {**base, **extra}

    def create_session(self) -> str:
        response = self.http.post("/create_session", headers=self.headers())
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        events = parse_sse(response.text)
        assert [name for name, _ in events] == ["task_id", "end"]
        task_id, final = resume(events)
        assert final is None, "`end` carries no data on /create_session"
        assert task_id
        self.sid = task_id
        return task_id

    def create(self, **payload: Any) -> Any:
        CreateSession(**payload)  # a payload the reference itself would accept
        return self.http.post("/create", json=payload, headers=self.headers())

    def list_tools(self) -> list[ToolSpec]:
        """`list_tools`: `/task_tools` first, falling back to `/tools` on a 404."""
        response = self.http.get("/retail-returns/task_tools", headers=self.headers())
        if response.status_code == 404:
            response = self.http.get("/retail-returns/tools", headers=self.headers())
        assert response.status_code == 200, response.text
        ListToolsOutput.model_validate(response.json())  # the reference model must accept it
        raw = response.json().get("terminal_tool")
        self.terminal = TerminalToolSpec(**raw) if raw else None
        return [ToolSpec(**tool) for tool in response.json()["tools"]]

    def call_tool(self, name: str, input: Mapping[str, Any] | None = None, **extra: Any) -> ToolOutput:
        """`call_tool`: SSE in, `res["ok"]` and the four `output` keys subscripted out."""
        body = {"name": name, "input": dict(input or {}), **extra}
        ToolCallRequest(**body)
        response = self.http.post("/retail-returns/call", json=body, headers=self.headers())
        assert response.status_code == 200, response.text
        _, res = resume(parse_sse(response.text))
        RunToolOutput.model_validate(res)  # every response is a RunToolOutput
        if res["ok"]:
            return ToolOutput(
                blocks=res["output"]["blocks"],
                metadata=res["output"]["metadata"],
                reward=res["output"]["reward"],
                finished=res["output"]["finished"],
            )
        raise ToolCallError(res.get("reason"), res["error"])

    def call_terminal_tool(self, message: str = "") -> ToolOutput:
        assert self.terminal is not None, "no terminal tool advertised"
        return self.call_tool(
            self.terminal.name, {} if self.terminal.arg is None else {self.terminal.arg: message}
        )

    def end(self) -> None:
        """`__aexit__`: `/delete`, then `/delete_session`, both ignoring failures."""
        assert self.http.post("/delete", headers=self.headers()).json() == {"sid": self.sid}
        assert self.http.post("/delete_session", headers=self.headers()).json() == {"sid": self.sid}


# --- the app under test ------------------------------------------------------------------


class _Door:
    def __init__(self, result: Any = None) -> None:
        self.calls: list[DoorCall] = []
        self.result = result if result is not None else {"refunded": True}

    def enter(self, call: DoorCall) -> Outcome:
        self.calls.append(call)
        return Outcome(outcome="committed", status=200, result=self.result)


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
    HANDLES = ["ORD-1041", "ORD-2298"]

    def __init__(self, decision: Decision | None = None, door: _Door | None = None) -> None:
        self.door = door or _Door()
        self.decision = decision or Decision(status=Status.PASSED)

    def environments(self):
        return ["retail-returns"]

    def splits(self, environment: str):
        return [Split("train", SplitType.TRAIN), Split("holdout")]

    def tools(self, environment: str):
        return _Catalogue().published()

    def task_handles(self, environment: str, split: str):
        return list(self.HANDLES)

    def open_episode(self, environment, *, split, index, task):
        handle = task if task is not None else self.HANDLES[index]
        return Episode(
            episode_id=f"ep-{handle}",
            prompt=f"The customer asks about {handle}.",
            door=self.door,  # type: ignore[arg-type]
            catalogue=_Catalogue(),
        )

    def grade(self, episode):
        return self.decision


def _stock(releases: _Releases | None = None) -> tuple[StockClient, _Releases]:
    releases = releases or _Releases()
    app = FastAPI()
    app.include_router(ors_router(releases))
    return StockClient(TestClient(app)), releases


def _started(releases: _Releases | None = None) -> tuple[StockClient, _Releases]:
    client, releases = _stock(releases)
    client.create_session()
    assert client.create(split="train", index=0).json() == {"sid": client.sid}
    return client, releases


# --- the normal flow --------------------------------------------------------------------


def test_the_normal_flow_ends_with_a_graded_reward() -> None:
    client, releases = _stock()

    # Discovery, before any episode.
    assert client.http.get("/list_environments").json() == ["retail-returns"]
    splits = client.http.get("/retail-returns/splits").json()
    assert [RefSplit(**one) for one in splits] == [
        RefSplit(name="train", type="train"),
        RefSplit(name="holdout", type="validation"),
    ]
    tasks = client.http.post("/retail-returns/tasks", json=ListTasks(split="train").model_dump())
    assert tasks.json() == {"env_name": "retail-returns", "tasks": ["ORD-1041", "ORD-2298"]}

    client.create_session()
    assert client.create(split="train", index=0).json() == {"sid": client.sid}
    assert client.http.post("/ping", headers=client.headers()).json() == {"status": "ok"}

    prompt = client.http.get("/retail-returns/prompt", headers=client.headers()).json()
    blocks = TypeAdapter(Blocks).validate_python(prompt)
    assert "ORD-1041" in blocks[0].text

    tools = client.list_tools()
    assert {tool.name for tool in tools} == {"look_up_order", "refund"}
    assert client.terminal is not None
    assert client.terminal.name not in {tool.name for tool in tools}

    result = client.call_tool("refund", {"order_id": "ORD-1041"})
    assert (result.reward, result.finished) == (None, False)
    assert json.loads(result.blocks[0].text) == {"refunded": True}

    final = client.call_terminal_tool("done")
    assert (final.reward, final.finished) == (1.0, True)
    assert final.metadata["futureagi_grading"]["graded"] is True

    assert client.http.post("/ping", headers=client.headers()).status_code == 200
    client.end()
    assert len(releases.door.calls) == 1


def test_an_ungraded_trial_reaches_a_stock_client_as_a_null_reward() -> None:
    decision = Decision(
        status=Status.ERRORED, failure_code="judge_undecided", failure_detail="no decision"
    )
    client, _ = _started(_Releases(decision))
    client.list_tools()
    final = client.call_terminal_tool()
    assert final.finished is True
    assert final.reward is None, "null, never 0"
    grading = final.metadata["futureagi_grading"]
    assert grading["graded"] is False and grading["code"] == "judge_undecided"


def test_a_graded_failure_is_a_real_zero() -> None:
    client, _ = _started(_Releases(Decision(status=Status.FAILED)))
    client.list_tools()
    assert client.call_terminal_tool().reward == 0.0


def test_tools_needs_no_session_and_matches_task_tools() -> None:
    client, _ = _stock()
    bare = client.http.get("/retail-returns/tools")  # no X-Session-ID at all
    assert bare.status_code == 200
    ListToolsOutput.model_validate(bare.json())
    client.create_session()
    client.create(split="train", index=0)
    assert client.http.get("/retail-returns/task_tools", headers=client.headers()).json() == bare.json()


def test_a_client_that_names_no_environment_is_redirected_to_the_default() -> None:
    """With no variant the stock client posts to bare paths; the reference redirects them."""
    client, _ = _started()
    ListToolsOutput.model_validate(client.http.get("/task_tools", headers=client.headers()).json())
    response = client.http.post(
        "/call", json={"name": "refund", "input": {"order_id": "o"}}, headers=client.headers()
    )
    _, res = resume(parse_sse(response.text))
    assert RunToolOutput.model_validate(res).root.ok is True


def test_a_payload_larger_than_one_chunk_reassembles_through_the_stock_parser() -> None:
    big = {"rows": [f"row {n} " + "word " * 40 for n in range(60)]}
    client, _ = _started(_Releases(door=_Door(big)))
    client.list_tools()
    response = client.http.post(
        "/retail-returns/call",
        json={"name": "look_up_order", "input": {"order_id": "o"}},
        headers=client.headers(),
    )
    events = parse_sse(response.text)
    names = [name for name, _ in events]
    assert names.count("chunk") >= 2 and names[-1] == "end"
    _, res = resume(events)
    assert json.loads(RunToolSuccess.model_validate(res).output.blocks[0].text) == big
    assert len(json.dumps(big)) > CHUNK_BYTES


# --- negative paths ----------------------------------------------------------------------


def test_an_unknown_split_is_a_400_on_tasks_and_on_create() -> None:
    client, _ = _stock()
    response = client.http.post("/retail-returns/tasks", json={"split": "nope"})
    assert (response.status_code, response.json()["detail"]) == (400, "Invalid split")

    client.create_session()
    response = client.create(split="nope", index=0)
    assert (response.status_code, response.json()["detail"]) == (400, "Invalid split")
    response = client.create(split="holdout", index=5)
    assert (response.status_code, response.json()["detail"]) == (400, "Invalid index")


def test_calling_before_create_is_refused() -> None:
    client, releases = _stock()
    client.create_session()
    response = client.http.post(
        "/retail-returns/call", json={"name": "refund", "input": {}}, headers=client.headers()
    )
    assert response.status_code >= 400
    assert releases.door.calls == []
    assert client.http.post("/ping", headers=client.headers()).status_code == 404


def test_an_unknown_tool_is_a_not_found_run_tool_error() -> None:
    client, releases = _started()
    with pytest.raises(ToolCallError) as raised:
        client.call_tool("query", {"sql": "select 1"})
    assert raised.value.reason == "not_found"
    assert releases.door.calls == []


def test_an_undeclared_argument_is_input_validation() -> None:
    client, _ = _started()
    with pytest.raises(ToolCallError) as raised:
        client.call_tool("refund", {"sql": "select 1"})
    assert raised.value.reason == "input_validation"


def test_a_call_after_finishing_is_episode_finished() -> None:
    client, releases = _started()
    client.list_tools()
    client.call_terminal_tool()
    for attempt in (
        lambda: client.call_tool("refund", {"order_id": "ORD-1041"}),
        lambda: client.call_terminal_tool(),
    ):
        with pytest.raises(ToolCallError) as raised:
            attempt()
        assert raised.value.reason == "episode_finished"
    assert releases.door.calls == []


def test_a_missing_session_header_is_a_400() -> None:
    client, _ = _stock()
    assert client.http.post("/create", json={"split": "train", "index": 0}).status_code == 400
    assert client.http.post("/retail-returns/call", json={"name": "x", "input": {}}).status_code == 400
    assert client.http.post("/ping").status_code == 400
    assert client.http.post("/delete").status_code == 400
    assert client.http.get("/retail-returns/task_tools").status_code == 400


def test_a_second_create_is_a_400() -> None:
    client, _ = _started()
    response = client.create(split="train", index=1)
    assert (response.status_code, response.json()["detail"]) == (400, "Session already exists")


def test_delete_is_quiet_for_a_session_it_does_not_know() -> None:
    """The reference client calls /delete in a `finally`, so a clean shutdown must be a 200."""
    client, _ = _stock()
    client.sid = "never-created"
    assert client.http.post("/delete", headers=client.headers()).json() == {"sid": "never-created"}
    client2, _ = _started()
    client2.end()
    client2.end()  # a second teardown after the dead-session path is also fine


# --- our deliberate extensions -----------------------------------------------------------


def test_extension_a_client_chosen_task_id_executes_once_and_replays() -> None:
    """ORS rejects an unknown task_id; ours runs it once, so a lost response is retryable."""
    client, releases = _started()
    body = {"name": "refund", "input": {"order_id": "ORD-1041"}, "task_id": "client-key-1"}
    first = client.http.post("/retail-returns/call", json=body, headers=client.headers())
    again = client.http.post("/retail-returns/call", json=body, headers=client.headers())
    assert parse_sse(first.text)[0] == ("task_id", "client-key-1")
    assert resume(parse_sse(first.text))[1] == resume(parse_sse(again.text))[1]
    assert len(releases.door.calls) == 1, "a replay must never reach the world twice"


def test_a_bare_unknown_task_id_is_the_references_error_and_runs_nothing() -> None:
    client, releases = _started()
    response = client.http.post(
        "/retail-returns/call", json={"task_id": "never-issued"}, headers=client.headers()
    )
    assert parse_sse(response.text) == [("error", "unknown task_id")]
    assert releases.door.calls == []


def test_extension_null_reward_means_ungraded_and_stock_fields_stay_valid() -> None:
    """`reward: null` is legal ORS (`Optional[float]`); the meaning rides in optional metadata."""
    decision = Decision(status=Status.ERRORED, failure_code="evidence_unmeasured")
    client, _ = _started(_Releases(decision))
    client.list_tools()
    final = client.call_terminal_tool()
    ToolOutput.model_validate(final.model_dump())
    assert final.reward is None and list(final.metadata) == ["futureagi_grading"]
