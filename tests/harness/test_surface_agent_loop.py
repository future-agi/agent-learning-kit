"""Tests for Phase 2 (Steps 2.2, 2.3, 2.4) & Step 5.3: shared surface agent loop & policies."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from fi.alk.harness.call_runner import CallRunnerContext
from fi.alk.harness.hosted_agent import AgentSpec
from fi.alk.harness.hosted_entrypoint import (
    NotWiredCallRunner,
    _default_build_call_runner,
)
from fi.alk.harness.hosted_scheduler import CallAborted
from fi.alk.harness.job import (
    CUA_ENDPOINT,
    AgentConnection,
    ExecutionMode,
    HarnessJob,
    RepositorySource,
    SourceKind,
)
from fi.alk.harness.process_runtime import EnvironmentRuntime, RuntimeState
from fi.alk.harness.scenario import Step
from fi.alk.harness.surface_agent import (
    CUA_TURN_PROTOCOL,
    EndpointSurfacePolicy,
    ModelSurfacePolicy,
    PolicyTurn,
    SurfaceAgentCallRunner,
    build_surface_policy_factory,
    run_surface_episode,
)
from fi.alk.harness.world_door import BROWSER_CUA_TOOLS, SurfaceExecutor

_PNG_1X1 = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01"
    b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
)


class _FakeBrowser:
    width = 1280
    height = 800

    def __init__(self, *, fail_selector: str | None = None) -> None:
        self.url = "https://portal.acme.test/orders"
        self.fail_selector = fail_selector
        self.clicked: list[str] = []

    def click_selector(self, selector: str) -> bool:
        if selector == self.fail_selector:
            raise RuntimeError("selector not visible")
        self.clicked.append(selector)
        return True

    def click(self, x: float, y: float, *, button: str = "left") -> None:
        self.clicked.append(f"({x},{y},{button})")

    def screenshot(self) -> bytes:
        return _PNG_1X1

    def current_url(self) -> str:
        return self.url

    def a11y_tree(self, max_nodes: int = 250) -> list[dict[str, Any]]:
        return [{"role": "button", "name": "Submit"}]


class _ScriptedPolicy:
    def __init__(self, turns: list[PolicyTurn | Exception]) -> None:
        self._turns = list(turns)
        self.seen_observations: list[dict[str, Any]] = []
        self.closed = False

    async def act(
        self, observation: dict[str, Any], *, task: dict[str, Any], tools: Any
    ) -> PolicyTurn:
        self.seen_observations.append(dict(observation))
        nxt = self._turns.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt

    async def close(self) -> None:
        self.closed = True


def _job(
    *,
    connector: str = "hosted_agent",
    endpoint: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> HarnessJob:
    source = (
        RepositorySource(
            kind=SourceKind.REMOTE,
            endpoint=endpoint or "https://agent.example.com/turn",
        )
        if connector == CUA_ENDPOINT
        else RepositorySource(kind=SourceKind.PROVIDER)
    )
    config = (
        {}
        if connector == CUA_ENDPOINT
        else {"name": "cua-agent", "instructions": "Complete the browser task cleanly."}
    )
    return HarnessJob(
        job_id="job-surface-1",
        run_id="run-surface-1",
        execution=ExecutionMode.LOCAL,
        source=source,
        agent=AgentConnection(connector=connector, config=config),
        metadata=metadata or {},
    )


def _context(
    tmp_path: Path,
    *,
    connector: str = "hosted_agent",
    environment_needs: list[str] | None = None,
    with_contract: bool = True,
    metadata: dict[str, Any] | None = None,
    secrets: dict[str, str] | None = None,
) -> CallRunnerContext:
    bundle = tmp_path / "bundle"
    bundle.mkdir(parents=True, exist_ok=True)
    if with_contract:
        body: dict[str, Any] = {"modality": "chat"}
        if environment_needs is not None:
            body["environment_needs"] = environment_needs
        (bundle / "contract.json").write_text(json.dumps(body), encoding="utf-8")
    return CallRunnerContext(
        job=_job(connector=connector, metadata=metadata),
        bundle_dir=bundle,
        work_directory=tmp_path,
        evidence_seam=None,
        target_provider_secret_values=dict(secrets or {}),
        attempt_number=1,
    )


# --- Step 2.2: Shared loop & selector tests -----------------------------------------------------


def test_loop_stops_on_done_and_feeds_action_error_back() -> None:
    browser = _FakeBrowser(fail_selector="#missing")
    executor = SurfaceExecutor(browser=browser)
    policy = _ScriptedPolicy(
        [
            PolicyTurn(
                actions=[("browser_click", {"selector": "#missing"})],
                done=False,
                message="Trying missing button",
                tokens=10,
            ),
            PolicyTurn(
                actions=[("browser_click", {"selector": "#submit"})],
                done=True,
                message="Clicked submit and finished.",
                tokens=15,
            ),
        ]
    )
    res = asyncio.run(
        run_surface_episode(
            policy,
            executor,
            task={"instruction": "Submit the form", "surface": "browser"},
            tools=BROWSER_CUA_TOOLS,
            max_steps=10,
            deadline_s=30.0,
        )
    )
    assert res.status == "completed"
    assert res.steps == 2
    assert res.turns == 2
    assert res.tokens == 25
    assert policy.closed is True
    assert browser.clicked == ["#submit"]
    # Action exception was fed back to the next observation as last_results[0].error without aborting.
    assert len(policy.seen_observations) == 2
    assert policy.seen_observations[1]["last_results"][0]["ok"] is False
    assert (
        "selector not visible"
        in policy.seen_observations[1]["last_results"][0]["error"]
    )


def test_loop_stops_at_max_steps_with_step_budget_exhausted() -> None:
    browser = _FakeBrowser()
    executor = SurfaceExecutor(browser=browser)
    policy = _ScriptedPolicy(
        [
            PolicyTurn(actions=[("browser_click", {"selector": "#a"})], done=False),
            PolicyTurn(actions=[("browser_click", {"selector": "#b"})], done=False),
            PolicyTurn(actions=[("browser_click", {"selector": "#c"})], done=False),
        ]
    )
    res = asyncio.run(
        run_surface_episode(
            policy,
            executor,
            task={"instruction": "Loop"},
            tools=BROWSER_CUA_TOOLS,
            max_steps=2,
            deadline_s=30.0,
        )
    )
    assert res.status == "step_budget_exhausted"
    assert res.steps == 2
    assert policy.closed is True


def test_loop_rejects_more_than_10_actions_as_policy_protocol_error() -> None:
    executor = SurfaceExecutor(browser=_FakeBrowser())
    too_many = [("browser_click", {"selector": f"#b{i}"}) for i in range(11)]
    policy = _ScriptedPolicy([PolicyTurn(actions=too_many, done=False)])
    with pytest.raises(CallAborted) as exc_info:
        asyncio.run(
            run_surface_episode(
                policy,
                executor,
                task={"instruction": "Spam"},
                tools=BROWSER_CUA_TOOLS,
            )
        )
    assert exc_info.value.code == "policy_protocol_error"
    assert policy.closed is True


def test_loop_wraps_policy_exception_as_target_agent_failed() -> None:
    executor = SurfaceExecutor(browser=_FakeBrowser())
    policy = _ScriptedPolicy([RuntimeError("model crashed")])
    with pytest.raises(CallAborted) as exc_info:
        asyncio.run(
            run_surface_episode(
                policy,
                executor,
                task={"instruction": "Crash"},
                tools=BROWSER_CUA_TOOLS,
            )
        )
    assert exc_info.value.code == "target_agent_failed"
    assert policy.closed is True


def test_selector_returns_surface_agent_only_when_environment_needs_is_set(
    tmp_path: Path,
) -> None:
    from fi.alk.harness.chat_worker import IsolatedChatCallRunner

    class _Adapter:
        async def upload_artifact(self, *_a: Any, **_k: Any) -> str:
            return "sha256:stub"

    # hosted_agent + environment_needs -> SurfaceAgentCallRunner
    ctx_browser = _context(
        tmp_path / "b1", connector="hosted_agent", environment_needs=["browser"]
    )
    assert isinstance(
        _default_build_call_runner(_Adapter(), ctx_browser), SurfaceAgentCallRunner
    )

    # cua_endpoint + environment_needs -> SurfaceAgentCallRunner
    ctx_ep = _context(
        tmp_path / "b2", connector=CUA_ENDPOINT, environment_needs=["desktop"]
    )
    assert isinstance(
        _default_build_call_runner(_Adapter(), ctx_ep), SurfaceAgentCallRunner
    )

    # hosted_agent WITHOUT environment_needs -> stays IsolatedChatCallRunner (chat unchanged)
    ctx_chat = _context(tmp_path / "b3", connector="hosted_agent", environment_needs=[])
    assert isinstance(
        _default_build_call_runner(_Adapter(), ctx_chat), IsolatedChatCallRunner
    )

    # Other connector with environment_needs -> stays IsolatedChatCallRunner (medium (a) in-sandbox agent!)
    ctx_repo = _context(
        tmp_path / "b4", connector="auto", environment_needs=["browser"]
    )
    assert isinstance(
        _default_build_call_runner(_Adapter(), ctx_repo), IsolatedChatCallRunner
    )

    # No contract.json -> NotWiredCallRunner
    ctx_none = _context(tmp_path / "b5", connector="hosted_agent", with_contract=False)
    assert isinstance(
        _default_build_call_runner(_Adapter(), ctx_none), NotWiredCallRunner
    )


def test_surface_agent_call_runner_requires_surface_and_computes_world_diff(
    tmp_path: Path,
) -> None:
    class _Adapter:
        def __init__(self) -> None:
            self.uploads: list[tuple[Any, str]] = []

        async def upload_artifact(
            self, data: bytes, *, kind: Any, scenario_key: str | None = None
        ) -> str:
            self.uploads.append((kind, scenario_key or ""))
            return f"sha256:{kind.value}"

    class _World:
        def __init__(self, browser: Any) -> None:
            self.browser_session = browser
            self.desktop_session = None
            self._rows: list[dict[str, Any]] = []

        def state(self) -> dict[str, Any]:
            return {"orders": list(self._rows)}

    ctx = _context(tmp_path, connector="hosted_agent", environment_needs=["browser"])
    scenario = SimpleNamespace(
        scenario_key="sc-1",
        scenario_id="id-1",
        situation="Approve order 42",
        surface_task={"start_url": "https://portal.acme.test/orders"},
    )
    runtime = EnvironmentRuntime(
        runtime_id="rt-0",
        bundle_digest="sha256:" + "0" * 64,
        world_index=0,
        state=RuntimeState.READY,
        endpoints={},
    )

    # Missing browser & desktop -> world_unavailable
    runner_no_surface = SurfaceAgentCallRunner(
        _Adapter(), ctx, policy_factory=lambda _s: _ScriptedPolicy([])
    )
    with pytest.raises(CallAborted) as exc_info:
        asyncio.run(runner_no_surface.run(scenario, runtime, world=_World(None)))
    assert exc_info.value.code == "world_unavailable"

    # With browser: mutates multiple rows and produces canonical world_snapshot.diff + transcript
    browser = _FakeBrowser()
    world = _World(browser)
    orig_click = browser.click_selector

    def _mutating_click(selector: str) -> bool:
        world._rows.append({"id": 42, "status": "approved"})
        world._rows.append({"id": 43, "status": "approved"})
        return orig_click(selector)

    browser.click_selector = _mutating_click  # type: ignore[method-assign]
    adapter = _Adapter()
    runner = SurfaceAgentCallRunner(
        adapter,
        ctx,
        policy_factory=lambda _s: _ScriptedPolicy(
            [
                PolicyTurn(
                    actions=[("browser_click", {"selector": "#approve"})],
                    done=True,
                    message="Approved orders 42 and 43.",
                    tokens=42,
                )
            ]
        ),
    )
    outcome = asyncio.run(runner.run(scenario, runtime, world=world))
    assert outcome.turns == 1
    assert outcome.stop_reason == "completed"
    assert outcome.evidence_collected is True
    assert outcome.tool_capture_failed is False
    assert outcome.world_diff == {
        "changes": [
            {
                "table": "orders",
                "key": [42],
                "kind": "added",
                "before": None,
                "after": {"id": 42, "status": "approved"},
                "fields": [],
            },
            {
                "table": "orders",
                "key": [43],
                "kind": "added",
                "before": None,
                "after": {"id": 43, "status": "approved"},
                "fields": [],
            },
        ],
        "skipped": [],
        "truncated": 0,
    }
    assert outcome.transcript_artifact == "sha256:transcript"


# --- Step 2.3 & Step 5.3: ModelSurfacePolicy tests ----------------------------------------------


@dataclass
class _StubFn:
    name: str
    arguments: str


@dataclass
class _StubToolCall:
    id: str
    function: _StubFn


class _StubMessage:
    def __init__(
        self, content: str | None = None, tool_calls: list[_StubToolCall] | None = None
    ) -> None:
        self.role = "assistant"
        self.content = content
        self.tool_calls = tool_calls or []


class _StubOpenAI:
    def __init__(self, responses: list[_StubMessage]) -> None:
        self._responses = list(responses)
        self.recorded_calls: list[dict[str, Any]] = []
        self.chat = SimpleNamespace(completions=self)

    async def create(self, **kwargs: Any) -> Any:
        # Deep-copy messages snapshot at call time so later mutations don't hide what was sent.
        self.recorded_calls.append(
            {
                "model": kwargs["model"],
                "messages": json.loads(json.dumps(kwargs["messages"])),
                "tools": kwargs["tools"],
            }
        )
        msg = self._responses.pop(0)
        return SimpleNamespace(
            choices=[SimpleNamespace(message=msg)],
            usage=SimpleNamespace(prompt_tokens=100, completion_tokens=20),
        )


def test_model_policy_maps_tool_calls() -> None:
    stub = _StubOpenAI(
        [
            _StubMessage(
                content="Clicking approve.",
                tool_calls=[
                    _StubToolCall(
                        id="call_1",
                        function=_StubFn(
                            name="browser_click", arguments='{"selector": "#approve"}'
                        ),
                    )
                ],
            ),
            _StubMessage(content="All done!", tool_calls=[]),
        ]
    )
    spec = AgentSpec(
        name="test-cua", instructions="Use browser tools to solve the task."
    )
    policy = ModelSurfacePolicy(spec, client=stub)
    browser = _FakeBrowser()
    res = asyncio.run(
        run_surface_episode(
            policy,
            SurfaceExecutor(browser=browser),
            task={
                "instruction": "Approve it",
                "start_url": "https://portal.acme.test",
                "surface": "browser",
            },
            tools=BROWSER_CUA_TOOLS,
        )
    )
    assert res.status == "completed"
    assert res.steps == 1
    assert res.tokens == 240
    assert browser.clicked == ["#approve"]
    assert len(stub.recorded_calls) == 2
    # Turn 2 includes the paired role="tool" message for call_1 before the next observation.
    turn2_roles = [m["role"] for m in stub.recorded_calls[1]["messages"]]
    assert "tool" in turn2_roles


def test_model_policy_trims_screenshots() -> None:
    # 5 turns -> 4 tool calls + 1 final done; only the last 3 screenshots remain as image_url.
    responses = [
        _StubMessage(
            tool_calls=[
                _StubToolCall(
                    id=f"c_{i}",
                    function=_StubFn(
                        name="browser_click", arguments='{"selector": "#next"}'
                    ),
                )
            ]
        )
        for i in range(4)
    ] + [_StubMessage(content="Done.")]
    stub = _StubOpenAI(responses)
    spec = AgentSpec(name="trim-cua", instructions="Navigate step by step.")
    policy = ModelSurfacePolicy(spec, client=stub)
    asyncio.run(
        run_surface_episode(
            policy,
            SurfaceExecutor(browser=_FakeBrowser()),
            task={"instruction": "Click next 4 times", "surface": "browser"},
            tools=BROWSER_CUA_TOOLS,
        )
    )
    final_messages = stub.recorded_calls[-1]["messages"]
    image_parts = [
        part
        for msg in final_messages
        if isinstance(msg.get("content"), list)
        for part in msg["content"]
        if part.get("type") == "image_url"
    ]
    omitted_parts = [
        part
        for msg in final_messages
        if isinstance(msg.get("content"), list)
        for part in msg["content"]
        if part.get("type") == "text" and part.get("text") == "[screenshot omitted]"
    ]
    assert len(image_parts) == 3
    assert len(omitted_parts) == 2


def test_reference_solver_hint_only_with_flag_and_never_leaks_environment_arguments(
    tmp_path: Path,
) -> None:
    solution_steps = [
        Step(
            tool="orders.approve",
            arguments={"order_id": "ORD-42"},
            environment_arguments={"internal_secret_token": "DO-NOT-LEAK-XYZ"},
        )
    ]
    scenario = SimpleNamespace(
        scenario_key="sc-ref",
        scenario_id="id-ref",
        solution=solution_steps,
    )

    # Without metadata.reference_solver -> NO hint in system prompt
    ctx_normal = _context(
        tmp_path / "n", connector="hosted_agent", environment_needs=["browser"]
    )
    policy_normal = build_surface_policy_factory(ctx_normal)(scenario)
    assert isinstance(policy_normal, ModelSurfacePolicy)
    normal_prompt = policy_normal._build_system_prompt({"instruction": "Approve order"})
    assert "Reference plan" not in normal_prompt
    assert "ORD-42" not in normal_prompt

    # With metadata.reference_solver=True -> hint present, environment_arguments NEVER leaked
    ctx_ref = _context(
        tmp_path / "r",
        connector="hosted_agent",
        environment_needs=["browser"],
        metadata={"reference_solver": True},
    )
    policy_ref = build_surface_policy_factory(ctx_ref)(scenario)
    assert isinstance(policy_ref, ModelSurfacePolicy)
    ref_prompt = policy_ref._build_system_prompt({"instruction": "Approve order"})
    assert "Reference plan (backend effects to achieve through the UI):" in ref_prompt
    assert "orders.approve" in ref_prompt
    assert "ORD-42" in ref_prompt
    assert "internal_secret_token" not in ref_prompt
    assert "DO-NOT-LEAK-XYZ" not in ref_prompt


# --- Step 2.4: EndpointSurfacePolicy (`alk.cua-turn.v1`) tests ----------------------------------


def test_endpoint_policy_happy_path_two_turns_and_bearer_header() -> None:
    seen_requests: list[tuple[dict[str, str], dict[str, Any]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_requests.append((dict(request.headers), body))
        if body["step"] == 0:
            return httpx.Response(
                200,
                json={
                    "actions": [
                        {"tool": "browser_click", "arguments": {"selector": "#approve"}}
                    ],
                    "done": False,
                    "message": "Step 1 click",
                },
            )
        return httpx.Response(
            200,
            json={"actions": [], "done": True, "message": "Completed order."},
        )

    transport = httpx.MockTransport(handler)
    policy = EndpointSurfacePolicy(
        "https://agent.example.com/turn",
        token="secret-bearer-token",
        episode_id="ep-99",
        transport=transport,
    )
    browser = _FakeBrowser()
    res = asyncio.run(
        run_surface_episode(
            policy,
            SurfaceExecutor(browser=browser),
            task={
                "instruction": "Approve",
                "start_url": "https://portal.acme.test",
                "surface": "browser",
            },
            tools=BROWSER_CUA_TOOLS,
        )
    )
    assert res.status == "completed"
    assert res.steps == 1
    assert res.turns == 2
    assert len(seen_requests) == 2

    hdr0, req0 = seen_requests[0]
    assert hdr0.get("authorization") == "Bearer secret-bearer-token"
    assert hdr0.get("x-fi-episode-id") == "ep-99"
    assert req0["protocol"] == CUA_TURN_PROTOCOL
    assert req0["observation"]["screenshot_png_b64"]
    assert any(t["name"] == "browser_click" for t in req0["tools"])
    assert seen_requests[1][1]["last_results"] == [{"ok": True}]


def test_endpoint_policy_omits_bearer_when_secret_unset() -> None:
    seen_headers: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append(dict(request.headers))
        return httpx.Response(200, json={"actions": [], "done": True, "message": "ok"})

    policy = EndpointSurfacePolicy(
        "https://agent.example.com/turn",
        token=None,
        transport=httpx.MockTransport(handler),
    )
    asyncio.run(
        run_surface_episode(
            policy,
            SurfaceExecutor(browser=_FakeBrowser()),
            task={"instruction": "Check"},
            tools=BROWSER_CUA_TOOLS,
        )
    )
    assert "authorization" not in seen_headers[0]


def test_endpoint_policy_oversize_response_raises_target_protocol_error() -> None:
    huge_payload = b'{"actions":[],"done":true,"message":"' + (b"x" * 2048) + b'"}'

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=huge_payload)

    policy = EndpointSurfacePolicy(
        "https://agent.example.com/turn",
        max_response_bytes=512,
        transport=httpx.MockTransport(handler),
    )
    with pytest.raises(CallAborted) as exc_info:
        asyncio.run(
            run_surface_episode(
                policy,
                SurfaceExecutor(browser=_FakeBrowser()),
                task={"instruction": "Oversize"},
                tools=BROWSER_CUA_TOOLS,
            )
        )
    assert exc_info.value.code == "target_protocol_error"


def test_endpoint_policy_unknown_tool_raises_policy_protocol_error() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "actions": [{"tool": "desktop_open_app", "arguments": {}}],
                "done": False,
                "message": "bad tool",
            },
        )

    policy = EndpointSurfacePolicy(
        "https://agent.example.com/turn",
        transport=httpx.MockTransport(handler),
    )
    with pytest.raises(CallAborted) as exc_info:
        asyncio.run(
            run_surface_episode(
                policy,
                SurfaceExecutor(browser=_FakeBrowser()),
                task={"instruction": "Unknown tool"},
                tools=BROWSER_CUA_TOOLS,
            )
        )
    assert exc_info.value.code == "policy_protocol_error"


def test_endpoint_policy_401_raises_target_auth_failed_without_retry() -> None:
    attempts = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(401, json={"detail": "invalid token"})

    policy = EndpointSurfacePolicy(
        "https://agent.example.com/turn",
        token="bad",
        transport=httpx.MockTransport(handler),
    )
    with pytest.raises(CallAborted) as exc_info:
        asyncio.run(
            run_surface_episode(
                policy,
                SurfaceExecutor(browser=_FakeBrowser()),
                task={"instruction": "Auth fail"},
                tools=BROWSER_CUA_TOOLS,
            )
        )
    assert exc_info.value.code == "target_auth_failed"
    assert attempts == 1


def test_endpoint_policy_timeout_and_connect_retry() -> None:
    def timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    policy_timeout = EndpointSurfacePolicy(
        "https://agent.example.com/turn",
        transport=httpx.MockTransport(timeout_handler),
    )
    with pytest.raises(CallAborted) as exc_info:
        asyncio.run(
            run_surface_episode(
                policy_timeout,
                SurfaceExecutor(browser=_FakeBrowser()),
                task={"instruction": "Timeout"},
                tools=BROWSER_CUA_TOOLS,
            )
        )
    assert exc_info.value.code == "target_timeout"

    connect_attempts = 0

    def flaky_connect(request: httpx.Request) -> httpx.Response:
        nonlocal connect_attempts
        connect_attempts += 1
        if connect_attempts == 1:
            raise httpx.ConnectError("transient dns", request=request)
        return httpx.Response(
            200, json={"actions": [], "done": True, "message": "recovered"}
        )

    policy_retry = EndpointSurfacePolicy(
        "https://agent.example.com/turn",
        transport=httpx.MockTransport(flaky_connect),
    )
    res = asyncio.run(
        run_surface_episode(
            policy_retry,
            SurfaceExecutor(browser=_FakeBrowser()),
            task={"instruction": "Retry"},
            tools=BROWSER_CUA_TOOLS,
        )
    )
    assert res.status == "completed"
    assert connect_attempts == 2


# --- P1 #3, #5, #6, #7, #8 & P2 regression tests ------------------------------------------------


def test_surface_task_dict_reads_real_scenario_instruction_first() -> None:
    from fi.alk.harness.scenario import Scenario, SurfaceTask
    from fi.alk.harness.surface_agent import _surface_task_dict

    real_scenario = Scenario(
        name="approve-order-42",
        instruction="Open order 42 in the portal and click Approve.",
        surface_task=SurfaceTask(
            category="core_workflow",
            start_url="https://portal.acme.test/orders/42",
        ),
    )
    task = _surface_task_dict(real_scenario)
    assert task["instruction"] == "Open order 42 in the portal and click Approve."
    assert task["start_url"] == "https://portal.acme.test/orders/42"
    assert task["surface"] == "browser"


def test_endpoint_policy_url_validation_and_redacted_schema_errors() -> None:
    for bad_url in (
        "",
        "http://agent.example.com/turn",
        "https://127.0.0.1/turn",
        "https://169.254.169.254/latest/meta-data",
        "https://[::1]/turn",
        "https://localhost/turn",
        "https://metadata.google.internal/turn",
        "https://service.local/turn",
        "https://intranet/turn",
        "https://user:pass@agent.example.com/turn",
    ):
        with pytest.raises(CallAborted) as exc_info:
            EndpointSurfacePolicy(bad_url)
        assert exc_info.value.code == "target_protocol_error", bad_url

    # Schema validation errors must never echo raw input_value back into the error string.
    secret_sentinel = "SENSITIVE_CUSTOMER_PAYLOAD_XYZ_987654"

    def bad_schema_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"actions": [], "done": "not-a-bool", "extra_secret": secret_sentinel},
        )

    policy = EndpointSurfacePolicy(
        "https://agent.example.com/turn",
        transport=httpx.MockTransport(bad_schema_handler),
    )
    with pytest.raises(CallAborted) as exc_info:
        asyncio.run(
            run_surface_episode(
                policy,
                SurfaceExecutor(browser=_FakeBrowser()),
                task={"instruction": "Check"},
                tools=BROWSER_CUA_TOOLS,
            )
        )
    assert exc_info.value.code == "target_protocol_error"
    assert secret_sentinel not in str(exc_info.value)


def test_wall_clock_timeouts_endpoint_model_and_episode_deadline() -> None:
    # 1. EndpointSurfacePolicy enforces wall-clock timeout across trickle-streaming chunks.
    class _TrickleStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            for _ in range(10):
                await asyncio.sleep(0.05)
                yield b" "

    async def slow_stream_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=_TrickleStream())

    ep_policy = EndpointSurfacePolicy(
        "https://agent.example.com/turn",
        timeout_seconds=0.12,
        transport=httpx.MockTransport(slow_stream_handler),
    )
    with pytest.raises(CallAborted) as exc_info:
        asyncio.run(
            run_surface_episode(
                ep_policy,
                SurfaceExecutor(browser=_FakeBrowser()),
                task={"instruction": "Trickle"},
                tools=BROWSER_CUA_TOOLS,
                deadline_s=5.0,
            )
        )
    assert exc_info.value.code == "target_timeout"

    # 2. ModelSurfacePolicy enforces per-turn wall-clock timeout and closes owned client.
    class _HungOpenAI:
        def __init__(self) -> None:
            self.closed = False
            self.chat = SimpleNamespace(completions=self)

        async def create(self, **_kwargs: Any) -> Any:
            await asyncio.sleep(5.0)
            return None

        async def close(self) -> None:
            self.closed = True

    hung_client = _HungOpenAI()
    model_policy = ModelSurfacePolicy(
        AgentSpec(name="m", instructions="Solve."),
        client=hung_client,
        timeout_seconds=0.05,
    )
    with pytest.raises(CallAborted) as exc_info2:
        asyncio.run(
            run_surface_episode(
                model_policy,
                SurfaceExecutor(browser=_FakeBrowser()),
                task={"instruction": "Hung model"},
                tools=BROWSER_CUA_TOOLS,
                deadline_s=5.0,
            )
        )
    assert exc_info2.value.code == "target_timeout"
    assert hung_client.closed is False  # caller-owned client is not closed

    # Owned client IS closed by ModelSurfacePolicy.close()
    owned_client = _HungOpenAI()
    owned_policy = ModelSurfacePolicy(
        AgentSpec(name="m", instructions="Solve."),
        timeout_seconds=0.05,
    )
    owned_policy._client = owned_client
    asyncio.run(owned_policy.close())
    assert owned_client.closed is True

    # 3. Overall episode deadline_s interrupts a hung policy turn cleanly.
    class _HungPolicy:
        def __init__(self) -> None:
            self.closed = False

        async def act(self, *_a: Any, **_k: Any) -> PolicyTurn:
            await asyncio.sleep(5.0)
            return PolicyTurn(actions=[], done=True)

        async def close(self) -> None:
            self.closed = True

    hung_policy = _HungPolicy()
    res = asyncio.run(
        run_surface_episode(
            hung_policy,
            SurfaceExecutor(browser=_FakeBrowser()),
            task={"instruction": "Deadline"},
            tools=BROWSER_CUA_TOOLS,
            deadline_s=0.08,
        )
    )
    assert res.status == "deadline_exceeded"
    assert hung_policy.closed is True


def test_surface_timeout_keeps_started_call_and_agent_usage(tmp_path: Path) -> None:
    import dataclasses

    from fi.alk.harness.hosted_scheduler import CallOutcome

    class _Reporter:
        def __init__(self) -> None:
            self.recorded: list[dict[str, Any]] = []

        def record(self, **facts: Any) -> None:
            self.recorded.append(facts)

    class _Adapter:
        async def upload_artifact(self, *_a: Any, **_k: Any) -> str:
            return "sha256:t"

    class _World:
        def __init__(self) -> None:
            self.browser_session = _FakeBrowser()
            self.desktop_session = None

    reporter = _Reporter()
    ctx = dataclasses.replace(
        _context(tmp_path, connector="hosted_agent", environment_needs=["browser"]),
        usage_reporter=reporter,
    )
    scenario = SimpleNamespace(
        scenario_key="sc-timeout",
        scenario_id="id-timeout",
        instruction="Click then time out",
    )
    runtime = EnvironmentRuntime(
        runtime_id="rt-0",
        bundle_digest="sha256:" + "0" * 64,
        world_index=0,
        state=RuntimeState.READY,
        endpoints={},
    )
    policy = _ScriptedPolicy(
        [
            PolicyTurn(
                actions=[("browser_click", {"selector": "#ok"})],
                done=False,
                tokens=77,
            ),
            CallAborted("agent endpoint timed out", code="target_timeout"),
        ]
    )
    runner = SurfaceAgentCallRunner(_Adapter(), ctx, policy_factory=lambda _s: policy)
    with pytest.raises(CallAborted) as caught:
        asyncio.run(runner.run(scenario, runtime, world=_World()))

    assert caught.value.code == "target_timeout"
    assert isinstance(caught.value.partial, CallOutcome)
    assert caught.value.partial.turns == 1
    (record,) = reporter.recorded
    assert (record["outcome"], record["amount"], record["failure_domain"]) == (
        "failed",
        77,
        "agent",
    )


def test_tokens_recorded_before_policy_failure_and_evidence_capture_flags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import fi.alk.harness.surface_agent as sa
    from fi.alk.harness.process_runtime import RuntimeEndpoint

    recorded: list[int] = []

    async def _fake_record_usage(
        _reporter: Any, *, agent_tokens: int = 0, **_kw: Any
    ) -> None:
        recorded.append(agent_tokens)

    monkeypatch.setattr(sa, "_record_text_usage", _fake_record_usage)

    class _Adapter:
        async def upload_artifact(self, *_a: Any, **_k: Any) -> str:
            return "sha256:t"

    class _World:
        def __init__(self) -> None:
            self.browser_session = _FakeBrowser()
            self.desktop_session = None

    ctx = _context(tmp_path, connector="hosted_agent", environment_needs=["browser"])
    scenario = SimpleNamespace(
        scenario_key="sc-tok",
        scenario_id="id-tok",
        instruction="Click and fail",
    )
    runtime_no_db = EnvironmentRuntime(
        runtime_id="rt-0",
        bundle_digest="sha256:" + "0" * 64,
        world_index=0,
        state=RuntimeState.READY,
        endpoints={},
    )

    failing_policy = _ScriptedPolicy(
        [
            PolicyTurn(
                actions=[("browser_click", {"selector": "#ok"})],
                done=False,
                tokens=77,
            ),
            RuntimeError("second turn crashed"),
        ]
    )
    runner = SurfaceAgentCallRunner(
        _Adapter(), ctx, policy_factory=lambda _s: failing_policy
    )
    with pytest.raises(CallAborted):
        asyncio.run(runner.run(scenario, runtime_no_db, world=_World()))
    assert recorded == [77]

    # P1 #7: when world_db is present and _read_tool_trace returns None -> tool_capture_failed=True
    runtime_with_db = EnvironmentRuntime(
        runtime_id="rt-db",
        bundle_digest="sha256:" + "0" * 64,
        world_index=0,
        state=RuntimeState.READY,
        endpoints={
            "db": RuntimeEndpoint(
                capability="db",
                protocol="postgres",
                address="postgresql://u:p@127.0.0.1:5432/w0",
            )
        },
    )
    monkeypatch.setattr(sa, "_clear_tool_trace_calls", lambda _dsn: None)
    monkeypatch.setattr(sa, "_read_tool_trace", lambda _rt: None)
    ok_runner = SurfaceAgentCallRunner(
        _Adapter(),
        ctx,
        policy_factory=lambda _s: _ScriptedPolicy([PolicyTurn(actions=[], done=True)]),
    )
    outcome = asyncio.run(ok_runner.run(scenario, runtime_with_db, world=_World()))
    assert outcome.evidence_collected is False
    assert outcome.tool_capture_failed is True


def test_scheduler_failure_domains_and_lazy_policy_factory_validation(
    tmp_path: Path,
) -> None:
    from fi.alk.harness.hosted_scheduler import _domain_for, _is_retryable
    from fi.alk.harness.job import FailureDomain

    # P1 #6: all four surface/target policy error codes map to AGENT and are NOT retried.
    for code in (
        "target_auth_failed",
        "target_timeout",
        "target_protocol_error",
        "policy_protocol_error",
    ):
        assert _domain_for(code) is FailureDomain.AGENT
        assert _is_retryable(code) is False

    # P1 #8: bad cua_endpoint / hosted_agent config never raises during runner construction.
    class _Adapter:
        async def upload_artifact(self, *_a: Any, **_k: Any) -> str:
            return "sha256:t"

    bundle = tmp_path / "b"
    bundle.mkdir()
    (bundle / "contract.json").write_text(
        json.dumps({"modality": "chat", "environment_needs": ["browser"]}),
        encoding="utf-8",
    )
    bad_ep_job = HarnessJob(
        job_id="j1",
        run_id="r1",
        execution=ExecutionMode.LOCAL,
        source=RepositorySource(
            kind=SourceKind.REMOTE, endpoint="http://127.0.0.1/bad"
        ),
        agent=AgentConnection(connector=CUA_ENDPOINT, config={}),
    )
    ctx_bad_ep = CallRunnerContext(
        job=bad_ep_job,
        bundle_dir=bundle,
        work_directory=tmp_path,
        evidence_seam=None,
        target_provider_secret_values={},
        attempt_number=1,
    )
    runner = _default_build_call_runner(_Adapter(), ctx_bad_ep)
    assert isinstance(runner, SurfaceAgentCallRunner)

    class _World:
        browser_session = _FakeBrowser()
        desktop_session = None

    runtime = EnvironmentRuntime(
        runtime_id="rt-0",
        bundle_digest="sha256:" + "0" * 64,
        world_index=0,
        state=RuntimeState.READY,
        endpoints={},
    )
    with pytest.raises(CallAborted) as exc_info:
        asyncio.run(
            runner.run(
                SimpleNamespace(scenario_key="sc-bad", instruction="Test"),
                runtime,
                world=_World(),
            )
        )
    assert exc_info.value.code == "target_protocol_error"

    bad_hosted_job = HarnessJob(
        job_id="j2",
        run_id="r2",
        execution=ExecutionMode.LOCAL,
        source=RepositorySource(kind=SourceKind.PROVIDER),
        agent=AgentConnection(connector="hosted_agent", config={}),
    )
    ctx_bad_hosted = CallRunnerContext(
        job=bad_hosted_job,
        bundle_dir=bundle,
        work_directory=tmp_path,
        evidence_seam=None,
        target_provider_secret_values={},
        attempt_number=1,
    )
    runner_hosted = _default_build_call_runner(_Adapter(), ctx_bad_hosted)
    assert isinstance(runner_hosted, SurfaceAgentCallRunner)
    with pytest.raises(CallAborted) as exc_info2:
        asyncio.run(
            runner_hosted.run(
                SimpleNamespace(scenario_key="sc-bad-hosted", instruction="Test"),
                runtime,
                world=_World(),
            )
        )
    assert exc_info2.value.code == "target_protocol_error"


def test_surface_observe_failure_is_infrastructure_not_billed_as_agent(
    tmp_path: Path,
) -> None:
    import dataclasses

    from fi.alk.harness.hosted_scheduler import CallOutcome

    class _Reporter:
        def __init__(self) -> None:
            self.recorded: list[dict[str, Any]] = []

        def record(self, **facts: Any) -> None:
            self.recorded.append(facts)

    class _FailingUploadAdapter:
        async def upload_artifact(self, *_a: Any, **_k: Any) -> str:
            raise RuntimeError("lease expired")

    class _FlakyBrowser(_FakeBrowser):
        def __init__(self) -> None:
            super().__init__()
            self._shots = 0

        def screenshot(self) -> bytes:
            self._shots += 1
            if self._shots >= 2:
                raise ConnectionError("cdp pipe closed")
            return super().screenshot()

    class _World:
        def __init__(self) -> None:
            self.browser_session = _FlakyBrowser()
            self.desktop_session = None

    class _TokenPolicy(_ScriptedPolicy):
        def __init__(self) -> None:
            super().__init__(
                [
                    PolicyTurn(
                        actions=[("browser_click", {"selector": "#ok"})],
                        done=False,
                        tokens=77,
                    ),
                ]
            )
            self.tokens = 0

        async def act(self, obs, *, task, tools):
            turn = await super().act(obs, task=task, tools=tools)
            self.tokens += turn.tokens
            return turn

    reporter = _Reporter()
    ctx = dataclasses.replace(
        _context(tmp_path, connector="hosted_agent", environment_needs=["browser"]),
        usage_reporter=reporter,
    )
    scenario = SimpleNamespace(
        scenario_key="sc-observe-fail",
        scenario_id="id-observe-fail",
        instruction="Click then sandbox observe fails",
    )
    runtime = EnvironmentRuntime(
        runtime_id="rt-0",
        bundle_digest="sha256:" + "0" * 64,
        world_index=0,
        state=RuntimeState.READY,
        endpoints={},
    )
    policy = _TokenPolicy()
    runner = SurfaceAgentCallRunner(
        _FailingUploadAdapter(),
        ctx,
        policy_factory=lambda _sc: policy,
    )
    with pytest.raises(CallAborted) as caught:
        asyncio.run(runner.run(scenario, runtime, world=_World()))

    assert caught.value.code == "call_failed"
    assert isinstance(caught.value.partial, CallOutcome)
    assert caught.value.partial.turns == 1
    (record,) = reporter.recorded
    assert (record["outcome"], record["amount"], record["failure_domain"]) == (
        "failed",
        77,
        "infrastructure",
    )


def test_loop_stops_after_max_turns_even_with_zero_actions_non_done() -> None:
    executor = SurfaceExecutor(browser=_FakeBrowser())
    policy = _ScriptedPolicy(
        [
            PolicyTurn(actions=[], done=False, message="Thinking"),
            PolicyTurn(actions=[], done=True, message="Should never run"),
        ]
    )
    res = asyncio.run(
        run_surface_episode(
            policy,
            executor,
            task={"instruction": "Check once", "surface": "browser"},
            tools=BROWSER_CUA_TOOLS,
            max_steps=10,
            max_turns=1,
            deadline_s=30.0,
        )
    )
    assert res.status == "turn_budget_exhausted"
    assert res.turns == 1
    assert res.steps == 0
    assert len(policy.seen_observations) == 1
    assert policy.closed is True


@pytest.mark.parametrize("token", ["tok-probe-secret", None])
def test_probe_endpoint_happy_path_headers_and_single_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, token: str | None
) -> None:
    from fi.alk.harness.surface_agent import probe_endpoint

    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"actions": [], "done": False, "message": "ok"})

    transport = httpx.MockTransport(handler)
    orig_init = EndpointSurfacePolicy.__init__

    def _patched_init(self: Any, *args: Any, **kwargs: Any) -> None:
        kwargs.setdefault("transport", transport)
        orig_init(self, *args, **kwargs)

    monkeypatch.setattr(EndpointSurfacePolicy, "__init__", _patched_init)

    job = _job(connector=CUA_ENDPOINT, endpoint="https://agent.example.com/turn")
    scenario = SimpleNamespace(
        scenario_key="sc-probe",
        instruction="Open the portal and check status.",
    )
    world = SimpleNamespace(browser_session=_FakeBrowser(), desktop_session=None)
    result = asyncio.run(
        probe_endpoint(
            job,
            tmp_path,
            scenario,
            world,
            token=token,
        )
    )
    assert result.turns == 1
    assert result.status == "turn_budget_exhausted"
    assert len(seen) == 1
    headers = seen[0].headers
    assert headers["x-fi-episode-id"].startswith("validate-")
    if token:
        assert headers["authorization"] == f"Bearer {token}"
    else:
        assert "authorization" not in headers
    body = json.loads(seen[0].content.decode("utf-8"))
    assert body["protocol"] == CUA_TURN_PROTOCOL
    assert body["episode_id"].startswith("validate-")


def test_loop_reports_observe_timeout_distinctly_from_policy_deadline() -> None:
    import time

    class _StalledBrowser(_FakeBrowser):
        def screenshot(self) -> bytes:
            time.sleep(0.3)
            return super().screenshot()

    policy = _ScriptedPolicy([PolicyTurn(actions=[], done=True)])
    res = asyncio.run(
        run_surface_episode(
            policy,
            SurfaceExecutor(browser=_StalledBrowser()),
            task={"instruction": "Slow observe", "surface": "browser"},
            tools=BROWSER_CUA_TOOLS,
            deadline_s=0.05,
        )
    )
    assert res.status == "observe_timeout"
    assert res.turns == 0
    assert policy.closed is True


def test_loop_reports_deadline_exceeded_when_later_turn_observe_crosses_run_deadline() -> (
    None
):
    import time

    class _NormalObserveBrowser(_FakeBrowser):
        def __init__(self) -> None:
            super().__init__()
            self.calls = 0

        def screenshot(self) -> bytes:
            self.calls += 1
            if self.calls >= 2:
                time.sleep(0.08)
            return super().screenshot()

    class _SlowFirstTurnPolicy(_ScriptedPolicy):
        async def act(self, obs, *, task, tools):
            await asyncio.sleep(0.08)
            return await super().act(obs, task=task, tools=tools)

    policy = _SlowFirstTurnPolicy(
        [
            PolicyTurn(actions=[], done=False, message="Turn 1"),
            PolicyTurn(actions=[], done=True, message="Turn 2"),
        ]
    )
    res = asyncio.run(
        run_surface_episode(
            policy,
            SurfaceExecutor(browser=_NormalObserveBrowser()),
            task={"instruction": "Multi-turn deadline", "surface": "browser"},
            tools=BROWSER_CUA_TOOLS,
            deadline_s=0.11,
        )
    )
    assert res.status == "deadline_exceeded"
    assert res.turns == 1
    assert policy.closed is True


def test_surface_agent_call_runner_loads_reference_image_slugged_and_caps_size(
    tmp_path: Path, monkeypatch
) -> None:
    import base64
    from fi.alk.harness.cua_rl_lane import (
        DEFAULT_MAX_REFERENCE_IMAGE_BYTES,
        load_surface_reference_png,
    )

    class _Adapter:
        async def upload_artifact(self, *_a: Any, **_k: Any) -> str:
            return "sha256:t"

    class _World:
        def __init__(self) -> None:
            self.browser_session = _FakeBrowser()
            self.desktop_session = None

    class _CapturingPolicy:
        def __init__(self) -> None:
            self.seen_tasks: list[dict[str, Any]] = []

        async def act(self, obs, *, task, tools):
            del obs, tools
            self.seen_tasks.append(dict(task))
            return PolicyTurn(actions=[], done=True, message="done")

        async def close(self) -> None:
            pass

    ctx = _context(tmp_path / "run", connector="hosted_agent", environment_needs=["browser"])
    scenarios_dir = ctx.bundle_dir / "scenarios"
    # Invalid / non-dict scenario.json files must be skipped safely during slug scan.
    bad_dir = scenarios_dir / "00_corrupt"
    bad_dir.mkdir(parents=True)
    (bad_dir / "scenario.json").write_text("{not-json", encoding="utf-8")
    list_dir = scenarios_dir / "01_list"
    list_dir.mkdir(parents=True)
    (list_dir / "scenario.json").write_text("[]", encoding="utf-8")

    # Slugged folder whose scenario_key matches "sc-ref".
    slug_dir = scenarios_dir / "folder_slug"
    slug_dir.mkdir(parents=True)
    png_bytes = b"\x89PNG\r\n\x1a\nFAKEPNG"
    (slug_dir / "ref.png").write_bytes(png_bytes)
    (slug_dir / "scenario.json").write_text(
        json.dumps(
            {
                "scenario_key": "sc-ref",
                "name": "display-name",
                "instruction": "Match the reference screenshot.",
                "surface_task": {
                    "category": "core_workflow",
                    "reference_image": "  ref.png  ",
                },
            }
        ),
        encoding="utf-8",
    )

    scenario = SimpleNamespace(
        scenario_key="sc-ref",
        scenario_id="id-ref",
        instruction="Match the reference screenshot.",
    )
    runtime = EnvironmentRuntime(
        runtime_id="rt-0",
        bundle_digest="sha256:" + "0" * 64,
        world_index=0,
        state=RuntimeState.READY,
        endpoints={},
    )

    policy = _CapturingPolicy()
    runner = SurfaceAgentCallRunner(_Adapter(), ctx, policy_factory=lambda _s: policy)
    outcome = asyncio.run(runner.run(scenario, runtime, world=_World()))
    assert outcome.stop_reason == "completed"
    assert len(policy.seen_tasks) == 1
    assert policy.seen_tasks[0]["reference_png_b64"] == base64.b64encode(
        png_bytes
    ).decode("ascii")

    # Oversized reference image fails open in SurfaceAgentCallRunner (no crash, key omitted)
    # while load_surface_reference_png(..., fail_open=False) raises OSError for lane_releases.
    monkeypatch.setattr(
        "fi.alk.harness.surface_agent.DEFAULT_MAX_REFERENCE_IMAGE_BYTES", 4
    )
    policy2 = _CapturingPolicy()
    runner2 = SurfaceAgentCallRunner(_Adapter(), ctx, policy_factory=lambda _s: policy2)
    outcome2 = asyncio.run(runner2.run(scenario, runtime, world=_World()))
    assert outcome2.stop_reason == "completed"
    assert "reference_png_b64" not in policy2.seen_tasks[0]

    with pytest.raises(OSError, match="exceeds max_bytes"):
        load_surface_reference_png(
            scenarios_dir,
            "ref.png",
            ("sc-ref",),
            max_bytes=4,
            fail_open=False,
        )

    # Unreadable file raises OSError when fail_open=False and returns None when fail_open=True.
    ref_path = slug_dir / "ref.png"
    original_open = Path.open

    def _fail_open(self: Path, *args: Any, **kwargs: Any) -> Any:
        if self == ref_path.resolve():
            raise PermissionError("denied")
        return original_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", _fail_open)
    assert (
        load_surface_reference_png(
            scenarios_dir,
            "ref.png",
            ("sc-ref",),
            max_bytes=DEFAULT_MAX_REFERENCE_IMAGE_BYTES,
            fail_open=True,
        )
        is None
    )
    with pytest.raises(OSError, match="denied"):
        load_surface_reference_png(
            scenarios_dir,
            "ref.png",
            ("sc-ref",),
            max_bytes=None,
            fail_open=False,
        )


def test_run_surface_episode_completes_cleanly_on_desktop_terminate(
    tmp_path: Path,
) -> None:
    """Calling desktop_terminate with done=False (as ModelSurfacePolicy returns for any tool call)
    must complete the episode cleanly instead of looping into observe() -> desktop already terminated.
    """
    from fi.alk.harness.desktop_door import DesktopSession
    from fi.alk.harness.world_door import DESKTOP_CUA_TOOLS

    ds = DesktopSession(tmp_path / "desk_term", width=1024, height=768, start_browser=False)
    ds.screenshot = lambda: _PNG_1X1  # type: ignore[method-assign]
    ds.a11y_tree = lambda max_nodes=250: []  # type: ignore[attr-defined]
    try:
        executor = SurfaceExecutor(desktop=ds)
        policy = _ScriptedPolicy(
            [
                PolicyTurn(
                    actions=[("desktop_terminate", {"status": "success"})],
                    done=False,
                    message="Done.",
                    tokens=42,
                )
            ]
        )
        result = asyncio.run(
            run_surface_episode(
                policy,
                executor,
                task={"instruction": "Complete desktop task", "surface": "desktop"},
                tools=DESKTOP_CUA_TOOLS,
                max_steps=10,
            )
        )
        assert result.status == "completed"
        assert result.steps == 1
        assert result.turns == 1
        assert len(policy.seen_observations) == 1
        assert ds.terminated is True
        assert ds.terminate_status == "success"
        assert [c.name for c in result.calls] == ["desktop_terminate"]
        assert result.calls[0].ok is True
        assert policy.closed is True
    finally:
        ds.close()


def test_run_surface_episode_stops_trailing_actions_after_desktop_terminate(
    tmp_path: Path,
) -> None:
    """Trailing actions in the same turn after desktop_terminate must not run against the terminated desktop."""
    from fi.alk.harness.desktop_door import DesktopSession
    from fi.alk.harness.world_door import DESKTOP_CUA_TOOLS

    ds = DesktopSession(tmp_path / "desk_trail", width=1024, height=768, start_browser=False)
    ds.screenshot = lambda: _PNG_1X1  # type: ignore[method-assign]
    try:
        executor = SurfaceExecutor(desktop=ds)
        policy = _ScriptedPolicy(
            [
                PolicyTurn(
                    actions=[
                        ("desktop_wait", {"ms": 1}),
                        ("desktop_terminate", {"status": "success"}),
                        ("desktop_get_screen_size", {}),
                    ],
                    done=False,
                )
            ]
        )
        result = asyncio.run(
            run_surface_episode(
                policy,
                executor,
                task={"instruction": "Multi action then terminate", "surface": "desktop"},
                tools=DESKTOP_CUA_TOOLS,
                max_steps=10,
            )
        )
        assert result.status == "completed"
        assert result.steps == 2
        assert [c.name for c in result.calls] == ["desktop_wait", "desktop_terminate"]
        assert all(c.ok for c in result.calls)
    finally:
        ds.close()


def test_run_surface_episode_continues_when_desktop_terminate_invalid_status(
    tmp_path: Path,
) -> None:
    """Invalid desktop_terminate arguments feed back via last_results without ending the episode."""
    from fi.alk.harness.desktop_door import DesktopSession
    from fi.alk.harness.world_door import DESKTOP_CUA_TOOLS

    ds = DesktopSession(tmp_path / "desk_bad_term", width=1024, height=768, start_browser=False)
    ds.screenshot = lambda: _PNG_1X1  # type: ignore[method-assign]
    try:
        executor = SurfaceExecutor(desktop=ds)
        policy = _ScriptedPolicy(
            [
                PolicyTurn(
                    actions=[("desktop_terminate", {"status": "invalid"})],
                    done=False,
                ),
                PolicyTurn(
                    actions=[("desktop_terminate", {"status": "failure"})],
                    done=False,
                ),
            ]
        )
        result = asyncio.run(
            run_surface_episode(
                policy,
                executor,
                task={"instruction": "Recover from bad terminate status", "surface": "desktop"},
                tools=DESKTOP_CUA_TOOLS,
                max_steps=10,
            )
        )
        assert result.status == "completed"
        assert result.turns == 2
        assert result.steps == 2
        assert result.calls[0].ok is False
        assert "invalid terminate status" in result.calls[0].error
        assert policy.seen_observations[1]["last_results"][0]["ok"] is False
        assert result.calls[1].ok is True
        assert ds.terminated is True
        assert ds.terminate_status == "failure"
    finally:
        ds.close()


def test_multi_trial_desktop_session_reset_between_solvability_trials(
    tmp_path: Path,
) -> None:
    """Reusing one DesktopSession across multiple solvability trials resets termination cleanly."""
    from fi.alk.harness.desktop_door import DesktopSession
    from fi.alk.harness.world_door import DESKTOP_CUA_TOOLS

    ds = DesktopSession(tmp_path / "desk_multi", width=1024, height=768, start_browser=False)
    ds.screenshot = lambda: _PNG_1X1  # type: ignore[method-assign]
    ds._launch_workspace_terminal = lambda: None  # type: ignore[method-assign]
    try:
        executor = SurfaceExecutor(desktop=ds)
        for trial in range(2):
            policy = _ScriptedPolicy(
                [
                    PolicyTurn(
                        actions=[("desktop_get_screen_size", {})],
                        done=False,
                    ),
                    PolicyTurn(
                        actions=[("desktop_terminate", {"status": "success"})],
                        done=False,
                    ),
                ]
            )
            result = asyncio.run(
                run_surface_episode(
                    policy,
                    executor,
                    task={"instruction": f"Trial {trial}", "surface": "desktop"},
                    tools=DESKTOP_CUA_TOOLS,
                    max_steps=10,
                )
            )
            assert result.status == "completed"
            assert result.steps == 2
            assert ds.terminated is True
            ds.reset()
            assert ds.terminated is False
            assert ds.terminate_status is None
            assert ds.reset_failed is None
    finally:
        ds.close()
