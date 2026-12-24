"""The ORS endpoints, served from inside the sandbox.

The missing transport. `ors_adapter` maps the protocol onto an episode as pure functions;
this exposes them over HTTP so something can actually call them. It lives here rather than in
Platform because Platform does not import `fi.alk` at all -- ALK runs behind a sandbox
boundary -- so the environment's own process is the only place that can serve a world. Platform
authenticates the trainer, resolves which release and split it may touch, and proxies.

Mounted as a router on the existing sandbox app, with that app's own authorization dependency.
A second FastAPI app would mean a second port to open and a second auth story.

Wire shapes follow the reference implementation (`openreward` 0.1.170), read as source; see
`ORS_CONFORMANCE.md`. `/ping` is served because the reference client pings every ten seconds for
a session's whole life and declares the session dead after five failures. `/num_tasks`, `/task`,
`/task_range`, and `/task_groups` are served so lazy 12M-scale corpus releases can be addressed by
index or group without materialising full handle lists over HTTP; `/tasks` and `/task_range` refuse
responses larger than `MAX_TASK_LIST_HANDLES` (10,000) with 400 `split_too_large`.

The reference redirects bare paths (`/call`, `/tools`, ...) to the default environment, and its
client uses bare paths unless told an environment name, so those discovery and action paths are
redirected here too.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from typing import Any, Callable, Iterator, Protocol, Sequence

from fastapi import APIRouter, Header, HTTPException, Query, Request
from fastapi.responses import RedirectResponse, StreamingResponse
from pydantic import BaseModel

from . import ors_adapter
from .episode_driver import Episode, PublicTool, TerminalSpec
from .ors_adapter import OrsError, SessionStore, Split
from .reward_weighting import KNOWN_WEIGHTED_REWARDS
from .terminal_verdict import Decision

_SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
MAX_TASK_LIST_HANDLES = 10_000


class Releases(Protocol):
    """What the sandbox knows about the environments it is holding.

    Injected rather than reached for, so the routes can be tested without a world and so the
    sandbox stays the only thing that decides what exists.
    """

    def environments(self) -> list[str]: ...

    def splits(self, environment: str) -> list[Split]: ...

    def tools(self, environment: str) -> Sequence[PublicTool]:
        """The environment's published tools, for `/tools`, which needs no session."""
        ...

    def task_handles(self, environment: str, split: str) -> Sequence[str]: ...

    # Optional release extensions (checked via getattr so existing implementations stay valid):
    # - terminal(environment: str) -> TerminalSpec | None
    # - task_groups(environment: str, split: str) -> list[dict[str, Any]]
    # - agent_brief(environment: str, episode: Episode | None) -> str

    def open_episode(
        self, environment: str, *, split: str | None, index: int | None, task: str | None
    ) -> Episode:
        """Resolve the task server-side and build its episode.

        Resolution happens here so a caller cannot substitute a task, a grader or a seed: it
        passes a split and index, or an opaque handle, and nothing else.
        """
        ...

    def grade(self, episode: Episode) -> Decision | None:
        """The terminal decision for a finished episode, or None if it cannot be graded yet.

        Must decide through `terminal_verdict.decide`, and must pass it `world_failures` read
        from the episode's action log (`call_runner.world_failure_notices` ->
        `world_failure_reasons`). The hosted driver refuses to grade a trial whose calls our
        own door failed on; a grader that leaves `world_failures` out would hand a trainer a
        reward for exactly those trials.
        """
        ...


def _refuse(exc: OrsError) -> HTTPException:
    detail = f"{exc.code}: {exc.detail}" if exc.code else exc.detail
    return HTTPException(status_code=exc.status, detail=detail, headers=exc.headers or None)


def _shaped(
    tools: Sequence[PublicTool],
    fmt: str | None,
    *,
    speech_tool: str | None = ors_adapter._UNSET,
    terminal: TerminalSpec | None = None,
) -> dict[str, Any]:
    """The tools in the asked format; an unknown format is a 400 that lists the supported ones.

    ``speech_tool=`` (a name, or None for no conversation) is passed only where an episode is known.
    """
    try:
        return ors_adapter.tools_response(
            tools, fmt, speech_tool=speech_tool, terminal=terminal
        )
    except ors_adapter.UnknownToolFormat as exc:
        raise HTTPException(
            status_code=400,
            detail={
                "error": "unknown_tool_format",
                "message": str(exc),
                "supported": list(ors_adapter.TOOL_FORMATS),
            },
        ) from exc


class _ListTasks(BaseModel):
    split: str


class _TaskAtIndex(BaseModel):
    split: str
    index: int


class _TaskRange(BaseModel):
    split: str
    start: int
    end: int


class _CreateBody(BaseModel):
    env_name: str | None = None
    task_spec: Any = None
    split: str | None = None
    index: int | None = None
    weighted_reward: str | None = None


class _ToolCall(BaseModel):
    # `name` is optional only so a bare `{"task_id"}` reconnect parses; see `call_events`.
    name: str = ""
    input: dict[str, Any] = {}
    task_id: str | None = None


class _CheckpointBody(BaseModel):
    label: str = ""


class _ForkBody(BaseModel):
    checkpoint_id: str


class _BatchCreateItem(BaseModel):
    session_id: str | None = None
    env_name: str | None = None
    task_spec: Any = None
    split: str | None = None
    index: int | None = None
    weighted_reward: str | None = None


class _BatchCreateBody(BaseModel):
    items: list[_BatchCreateItem]


class _BatchCallItem(BaseModel):
    session_id: str
    env_name: str | None = None
    name: str
    input: dict[str, Any] = {}
    task_id: str | None = None


class _BatchCallBody(BaseModel):
    calls: list[_BatchCallItem]


def ors_router(
    releases: Releases,
    *,
    store: SessionStore | None = None,
    authorize: Callable[..., Any] | None = None,
) -> APIRouter:
    """The ORS routes for one sandbox.

    `authorize` is the host app's dependency; passing None leaves the routes open, which is
    only right when something in front of them has already authenticated the caller.
    """
    sessions = store or SessionStore()
    router = APIRouter(dependencies=[authorize] if authorize is not None else [])

    def _session(sid: str | None):
        try:
            return sessions.require(sid)
        except OrsError as exc:
            raise _refuse(exc) from exc

    def _episode(sid: str | None) -> Episode:
        session = _session(sid)
        try:
            return ors_adapter.require_episode(session)
        except OrsError as exc:
            raise _refuse(exc) from exc

    def _environment(name: str | None) -> str:
        """A known environment name; the first one when none is given, as the reference does."""
        known = releases.environments()
        name = name or (known[0] if known else "")
        if name not in known:
            raise HTTPException(status_code=404, detail=f"unknown environment {name!r}")
        return name

    def _weighted(asked: str | None) -> str | None:
        if asked is None:
            return None
        if asked not in KNOWN_WEIGHTED_REWARDS:
            raise HTTPException(
                status_code=400,
                detail=f"weighted_reward_invalid: supported: {', '.join(sorted(KNOWN_WEIGHTED_REWARDS))}",
            )
        return asked

    def _arm(episode: Episode) -> None:
        arm = getattr(releases, "arm_weighted_reward", None)
        if arm is not None:
            arm(episode)  # releases without it: the block reads not_supported

    # --- vectorized batching (registered before /{environment}/* wildcard routes) ------

    @router.post("/batch/create")
    async def batch_create(body: _BatchCreateBody) -> dict[str, Any]:
        """Vectorized concurrent creation of N trainer sessions/episodes across runtime lanes."""
        sessions.reap()

        def _create_one(item: _BatchCreateItem) -> dict[str, Any]:
            created_sid = False
            sid = item.session_id
            try:
                if not sid:
                    sid = sessions.create().sid
                    created_sid = True
                session = sessions.require(sid)
                env_name = _environment(item.env_name)
                weighted = _weighted(item.weighted_reward)
                has_task = item.task_spec is not None
                has_index = item.split is not None and item.index is not None
                if has_task == has_index or (item.split is None) != (item.index is None):
                    if created_sid and sid:
                        sessions.forget(sid)
                    return {"ok": False, "sid": sid, "error": "give exactly one of task_spec, or split with index"}
                with session.lock:
                    ors_adapter.check_unopened(session)
                    episode = releases.open_episode(
                        env_name,
                        split=item.split,
                        index=item.index,
                        task=str(item.task_spec) if has_task else None,
                    )
                    if weighted is not None:
                        _arm(episode)
                    ors_adapter.create_episode(session, episode)
                    session.weighted_reward = weighted
                return {
                    "ok": True,
                    "sid": sid,
                    "environment": env_name,
                    "prompt": ors_adapter.prompt_blocks(episode.observe()),
                }
            except Exception as exc:  # noqa: BLE001 - isolate per-item failure so sibling lanes are never leaked
                if created_sid and sid:
                    try:
                        ors_adapter.delete_session(sessions, sid)
                    except Exception:  # noqa: BLE001
                        pass
                detail = getattr(exc, "detail", str(exc))
                return {"ok": False, "sid": sid, "error": str(detail)}

        results = await asyncio.gather(*(asyncio.to_thread(_create_one, item) for item in body.items))
        return {"results": list(results)}

    @router.post("/batch/call")
    async def batch_call(body: _BatchCallBody) -> dict[str, Any]:
        """Vectorized concurrent tool execution across N active trainer sessions.

        Delegates through ``ors_adapter.call_events`` with unique per-call ``task_id`` defaults so
        idempotency replay, request-conflict detection, and terminal reward replay match ``/{env}/call``.
        """

        def _call_one(item: _BatchCallItem) -> dict[str, Any]:
            action_id = item.task_id or uuid.uuid4().hex
            try:
                session = sessions.require(item.session_id)
                chunks: list[str] = []
                err_msg: str | None = None
                cur_event = ""
                for raw_event in ors_adapter.call_events(
                    session,
                    name=item.name,
                    arguments=item.input,
                    task_id=action_id,
                    grade=releases.grade,
                ):
                    for line in raw_event.splitlines():
                        if line.startswith("event: "):
                            cur_event = line[7:].strip()
                        elif line.startswith("data: "):
                            val = line[6:]
                            if cur_event in ("chunk", "end"):
                                chunks.append(val)
                            elif cur_event == "error":
                                err_msg = val
                if err_msg is not None:
                    return {"sid": item.session_id, "task_id": action_id, "ok": False, "error": err_msg}
                parsed = json.loads("".join(chunks)) if chunks else {"ok": False, "error": "empty_response"}
                return {"sid": item.session_id, "task_id": action_id, **parsed}
            except Exception as exc:  # noqa: BLE001 - isolate per-item failure so sibling calls still return
                detail = getattr(exc, "detail", str(exc))
                return {"sid": item.session_id, "task_id": action_id, "ok": False, "error": str(detail)}

        results = await asyncio.gather(*(asyncio.to_thread(_call_one, item) for item in body.calls))
        return {"results": list(results)}

    # --- discovery ---------------------------------------------------------------------

    @router.get("/list_environments")
    async def list_environments() -> list[str]:
        return releases.environments()

    @router.get("/{environment}/splits")
    async def splits(environment: str) -> list[dict[str, Any]]:
        return ors_adapter.splits_response(releases.splits(_environment(environment)))

    def _split_handles(environment: str, split: str) -> Sequence[str]:
        if split not in [one.name for one in releases.splits(environment)]:
            raise HTTPException(status_code=400, detail="Invalid split")
        return releases.task_handles(environment, split)

    def _terminal_for(environment: str) -> TerminalSpec | None:
        getter = getattr(releases, "terminal", None)
        if callable(getter):
            return getter(environment)
        return None

    @router.post("/{environment}/tasks")
    async def tasks(environment: str, body: _ListTasks) -> dict[str, Any]:
        environment = _environment(environment)
        handles = _split_handles(environment, body.split)
        if len(handles) > MAX_TASK_LIST_HANDLES:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"split_too_large: split {body.split!r} has {len(handles)} tasks "
                    f"(max {MAX_TASK_LIST_HANDLES}); use /task_groups, /task, or /task_range"
                ),
            )
        return ors_adapter.tasks_response(environment, list(handles))

    @router.post("/{environment}/num_tasks")
    async def num_tasks(environment: str, body: _ListTasks) -> dict[str, Any]:
        environment = _environment(environment)
        handles = _split_handles(environment, body.split)
        return {"env_name": environment, "split": body.split, "num_tasks": len(handles)}

    @router.post("/{environment}/task")
    async def task_at(environment: str, body: _TaskAtIndex) -> dict[str, Any]:
        environment = _environment(environment)
        handles = _split_handles(environment, body.split)
        if body.index < 0 or body.index >= len(handles):
            raise HTTPException(status_code=400, detail="Invalid index")
        return {
            "env_name": environment,
            "split": body.split,
            "index": body.index,
            "task": handles[body.index],
        }

    @router.post("/{environment}/task_range")
    async def task_range(environment: str, body: _TaskRange) -> dict[str, Any]:
        environment = _environment(environment)
        handles = _split_handles(environment, body.split)
        if body.start < 0 or body.end < body.start or body.end > len(handles):
            raise HTTPException(status_code=400, detail="Invalid range")
        if body.end - body.start > MAX_TASK_LIST_HANDLES:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"split_too_large: requested {body.end - body.start} tasks "
                    f"(max {MAX_TASK_LIST_HANDLES})"
                ),
            )
        return {
            "env_name": environment,
            "split": body.split,
            "start": body.start,
            "end": body.end,
            "tasks": [handles[i] for i in range(body.start, body.end)],
        }

    @router.post("/{environment}/task_groups")
    async def task_groups(environment: str, body: _ListTasks) -> dict[str, Any]:
        environment = _environment(environment)
        handles = _split_handles(environment, body.split)
        getter = getattr(releases, "task_groups", None)
        if callable(getter):
            groups = list(getter(environment, body.split))
        else:
            groups = [{"key": body.split, "labels": {}, "start": 0, "count": len(handles)}]
        return {"env_name": environment, "split": body.split, "groups": groups}

    @router.get("/{environment}/tools")
    async def tools(
        environment: str, format: str | None = Query(default=None)
    ) -> dict[str, Any]:  # noqa: A002
        """Needs no session: the reference client asks before it has one. `format` picks the
        shape (ors, openai, anthropic, mcp); an unknown one is a 400 naming the supported ones."""
        environment = _environment(environment)
        return _shaped(
            releases.tools(environment), format, terminal=_terminal_for(environment)
        )

    # --- lifecycle ---------------------------------------------------------------------

    @router.post("/create_session")
    async def create_session() -> StreamingResponse:
        return StreamingResponse(
            ors_adapter.create_session(sessions),
            media_type="text/event-stream",
            headers=_SSE_HEADERS,
        )

    @router.post("/ping")
    async def ping(
        x_session_id: str | None = Header(default=None, alias="X-Session-ID"),
    ) -> dict[str, Any]:
        try:
            return ors_adapter.ping(sessions, x_session_id)
        except OrsError as exc:
            raise _refuse(exc) from exc

    @router.get("/episode_log")
    def episode_log(  # sync: trace-log reads can query Postgres, so run off the event loop
        x_session_id: str | None = Header(default=None, alias="X-Session-ID"),
    ) -> dict[str, Any]:
        try:
            return ors_adapter.episode_log(sessions, x_session_id)
        except OrsError as exc:
            raise _refuse(exc) from exc

    @router.post("/create")
    def create(  # sync: opening restores a world and waits on the customer, so it runs off the event loop
        body: _CreateBody,
        x_session_id: str | None = Header(default=None, alias="X-Session-ID"),
    ) -> dict[str, Any]:
        # A plain def, so it runs off the loop: opening an episode resets a runtime lane.
        sessions.reap()  # an abandoned session's lane goes back before this create asks for one
        session = _session(x_session_id)
        try:
            ors_adapter.check_unopened(session)
        except OrsError as exc:
            raise _refuse(exc) from exc
        environment = _environment(body.env_name)
        weighted = _weighted(body.weighted_reward)
        # The reference's rule: a task handle, or a split together with an index; never both,
        # never neither, never half of the second form.
        has_task = body.task_spec is not None
        has_index = body.split is not None and body.index is not None
        if has_task == has_index or (body.split is None) != (body.index is None):
            raise HTTPException(
                status_code=400, detail="give exactly one of task_spec, or split with index"
            )
        if not has_task and body.split not in [one.name for one in releases.splits(environment)]:
            raise HTTPException(status_code=400, detail="Invalid split")
        # One create or teardown at a time per session: two creates would each lease a lane for a session that can
        # hold one, and a delete beside a create would forget a lane the create is still taking.
        with session.lock:
            try:
                ors_adapter.check_unopened(session)
            except OrsError as exc:
                raise _refuse(exc) from exc
            try:
                episode = releases.open_episode(
                    environment,
                    split=body.split,
                    index=body.index,
                    task=str(body.task_spec) if has_task else None,
                )
            except OrsError as exc:
                # E.g. every runtime lane is busy: the caller may try again.
                raise _refuse(exc) from exc
            except (KeyError, ValueError, IndexError) as exc:
                # A handle or index that resolves to nothing is the caller's error, not a fault.
                detail = f"unknown task: {exc}" if has_task else "Invalid index"
                raise HTTPException(status_code=400, detail=detail) from exc
            if weighted is not None:
                _arm(episode)
            try:
                created = ors_adapter.create_episode(session, episode)  # closes the episode if it refuses
            except OrsError as exc:
                raise _refuse(exc) from exc
            session.weighted_reward = weighted
            return created

    @router.get("/{environment}/prompt")
    async def prompt(
        environment: str,
        x_session_id: str | None = Header(default=None, alias="X-Session-ID"),
    ) -> list[dict[str, Any]]:
        return ors_adapter.prompt_blocks(_episode(x_session_id).observe())

    @router.get("/{environment}/task_tools")
    async def task_tools(
        environment: str,
        x_session_id: str | None = Header(default=None, alias="X-Session-ID"),
        format: str | None = Query(default=None),  # noqa: A002
    ) -> dict[str, Any]:
        """This environment has one set of tools, so these are the same as `/tools`, plus `speech_tool`: the tool this
        episode speaks to its person through, or null when it has no conversation. Every shape but `ors` (`openai`,
        `anthropic`, `mcp`: the ones that carry `speech_tool`) also carries `agent_brief` when the environment has
        one: the agent's role, the world's clock and what it may do, which no tool returns. The `ors` shape stays the
        standard's own."""
        environment = _environment(environment)
        episode = _episode(x_session_id)
        seen = episode.observe()
        listing = _shaped(
            seen.tools,
            format,
            speech_tool=seen.speech_tool,
            terminal=seen.terminal or _terminal_for(environment),
        )
        brief = getattr(releases, "agent_brief", None)
        provider_shape = (format or "ors").strip().lower() != "ors"
        if provider_shape and callable(brief) and (text := brief(environment, episode)):
            listing["agent_brief"] = text
        return listing

    # --- acting ------------------------------------------------------------------------

    @router.post("/{environment}/call")
    async def call(
        environment: str,
        body: _ToolCall,
        x_session_id: str | None = Header(default=None, alias="X-Session-ID"),
    ) -> StreamingResponse:
        _episode(x_session_id)  # refuse before streaming: a status code can't follow a 200
        session = _session(x_session_id)

        def stream() -> Iterator[str]:
            yield from ors_adapter.call_events(
                session,
                name=body.name,
                arguments=body.input,
                task_id=body.task_id,
                grade=releases.grade,
            )

        # The spec says a server returns SSE regardless of the Accept header.
        return StreamingResponse(stream(), media_type="text/event-stream", headers=_SSE_HEADERS)

    # --- checkpoint, fork, trajectory & vectorized batching ----------------------------

    @router.post("/{environment}/checkpoint")
    def checkpoint(
        environment: str,
        body: _CheckpointBody | None = None,
        x_session_id: str | None = Header(default=None, alias="X-Session-ID"),
    ) -> dict[str, Any]:
        _environment(environment)
        session = _session(x_session_id)
        episode = _episode(x_session_id)
        if not hasattr(episode, "checkpoint"):
            raise HTTPException(status_code=501, detail="this episode does not support checkpointing")
        with session.lock:
            return dict(episode.checkpoint(label=(body.label if body else "")))

    @router.post("/{environment}/fork")
    def fork(
        environment: str,
        body: _ForkBody,
        x_session_id: str | None = Header(default=None, alias="X-Session-ID"),
    ) -> dict[str, Any]:
        _environment(environment)
        session = _session(x_session_id)
        episode = _episode(x_session_id)
        if not hasattr(episode, "fork"):
            raise HTTPException(status_code=501, detail="this episode does not support forking")
        with session.lock:
            try:
                result = dict(episode.fork(body.checkpoint_id))
            except KeyError as exc:
                raise HTTPException(status_code=404, detail=f"unknown checkpoint: {exc}") from exc
            session.finished = False
            session.episode_log_snapshot = None
            door = getattr(episode, "door", None)
            if hasattr(door, "episode_log_snapshot"):
                door.episode_log_snapshot = None
            session.results.clear()
            session.requests.clear()
            return result

    @router.get("/{environment}/trajectory")
    def trajectory(
        environment: str,
        x_session_id: str | None = Header(default=None, alias="X-Session-ID"),
    ) -> dict[str, Any]:
        _environment(environment)
        episode = _episode(x_session_id)
        if not hasattr(episode, "trajectory"):
            raise HTTPException(status_code=501, detail="this episode does not record CUA trajectories")
        return dict(episode.trajectory())

    # --- finishing ---------------------------------------------------------------------

    # Plain defs: each waits for a create or a grade in flight on its session, which must not hold up the loop.
    @router.post("/delete")
    def delete(  # sync: closing joins the customer's thread
        x_session_id: str | None = Header(default=None, alias="X-Session-ID"),
    ) -> dict[str, Any]:
        try:
            return ors_adapter.delete_episode(sessions, x_session_id)
        except OrsError as exc:
            raise _refuse(exc) from exc

    @router.post("/delete_session")
    def delete_session(
        x_session_id: str | None = Header(default=None, alias="X-Session-ID"),
    ) -> dict[str, Any]:
        """Optional in the spec. Ends the session as `/delete` does, then forgets the id."""
        try:
            return ors_adapter.delete_session(sessions, x_session_id)
        except OrsError as exc:
            raise _refuse(exc) from exc

    # --- bare paths --------------------------------------------------------------------

    async def _to_default_environment(request: Request) -> RedirectResponse:
        # 308 keeps the method and body, which a POST to /call needs.
        target = f"/{_environment(None)}{request.url.path}"
        return RedirectResponse(
            f"{target}?{request.url.query}" if request.url.query else target, status_code=308
        )

    for path in (
        "/splits",
        "/tasks",
        "/num_tasks",
        "/task",
        "/task_range",
        "/task_groups",
        "/tools",
        "/task_tools",
        "/prompt",
        "/call",
    ):
        router.add_api_route(
            path, _to_default_environment, methods=["GET", "POST"], include_in_schema=False
        )

    return router
