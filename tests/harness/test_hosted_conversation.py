from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fi.alk.harness.backends import SessionSpec, ToolServer, ToolSpec
from fi.alk.harness.chat_policy import (
    ChatPolicyError,
    apply_chat_policy,
    load_chat_policy,
)
from fi.alk.harness.hosted_chat_entrypoint import HostedChatRuntime
from fi.alk.harness.hosted_conversation import (
    ConversationCapabilities,
    ConversationClient,
)
from fi.alk.harness.session import Event as RuntimeEvent


def _capabilities() -> ConversationCapabilities:
    conversation_id = "4f1ddaa9-569e-4ddd-bef0-74926bb42b16"
    prefix = (
        f"https://platform.example/simulate/api/harness/conversations/{conversation_id}"
    )
    return ConversationCapabilities.model_validate(
        {
            "schema_version": "futureagi.harness-conversation.v1",
            "conversation_id": conversation_id,
            "job_id": "job-1",
            "token": "token",
            "fence": "fence",
            "expires_at": (
                datetime.now(timezone.utc) + timedelta(minutes=10)
            ).isoformat(),
            "identity": {
                "app_name": "alk-harness",
                "user_id": "conversation-user",
            },
            "turn_context": {
                "conversation_id": conversation_id,
                "stage": "run",
                "event_watermark": 0,
                "command_watermark": 0,
            },
            "endpoints": {
                "commands": f"{prefix}/commands/",
                "events": f"{prefix}/events/",
                "rerun": f"{prefix}/rerun/",
                "adjust": f"{prefix}/adjust/",
                "run_status": f"{prefix}/run-status/",
                "workspace": f"{prefix}/workspace/",
                "session_store": f"{prefix}/session-store/",
                "session_store_append": f"{prefix}/session-store/append/",
            },
        }
    )


def test_conversation_turn_does_not_require_undeclared_history():
    from fi.alk.harness.chat import Conversation

    class StageStub:
        spent_usd = 0.25

        async def say(self, _message, on_event=None):
            del on_event

        async def __aexit__(self, *_args):
            return None

    conversation = Conversation(stage=StageStub(), stage_name="run")

    asyncio.run(conversation.say("what is happening?"))
    asyncio.run(conversation.close())
    assert conversation.spent_usd == 0.25


def test_conversation_client_starts_from_durable_command_watermark():
    capabilities = _capabilities()
    capabilities.turn_context["command_watermark"] = 7

    client = ConversationClient(capabilities)

    assert client.command_watermark == 7


def test_conversation_client_bounds_long_provider_call_ids():
    capabilities = _capabilities()

    class Transport:
        def __init__(self):
            self.body = None

        def request(self, _method, _url, *, headers, json_body=None, timeout):
            del headers, timeout
            self.body = json_body
            return type(
                "Response",
                (),
                {
                    "status_code": 200,
                    "body": {"acked_through_sequence": 1},
                },
            )()

    transport = Transport()
    client = ConversationClient(capabilities, transport=transport)

    asyncio.run(
        client.emit(
            "tool_started",
            function_call_id="provider-signature-" + ("x" * 500),
        )
    )

    call_id = transport.body["events"][0]["function_call_id"]
    assert len(call_id) <= 255
    assert call_id.startswith("call-")


def test_authoring_activity_pump_does_not_replay_existing_lines(tmp_path):
    events_path = tmp_path / "harness-events.jsonl"
    events_path.write_text(
        json.dumps(
            {
                "event_type": "harness.stage.done",
                "payload": {"stage": "scenarios", "status": 0},
            }
        )
        + "\n",
        encoding="utf-8",
    )

    class ActivityClient:
        def __init__(self):
            self.events = []

        async def emit(self, kind, **kwargs):
            self.events.append((kind, kwargs))

    runtime = object.__new__(HostedChatRuntime)
    runtime.workspace = tmp_path
    runtime.client = ActivityClient()
    runtime.stopping = asyncio.Event()

    async def exercise():
        task = asyncio.create_task(runtime._pump_authoring_activity())
        await asyncio.sleep(0)
        assert runtime.client.events == []
        with events_path.open("a", encoding="utf-8") as stream:
            stream.write(
                json.dumps(
                    {
                        "event_type": "harness.stage.done",
                        "payload": {"stage": "run", "status": 0},
                    }
                )
                + "\n"
            )
        for _ in range(20):
            if runtime.client.events:
                break
            await asyncio.sleep(0.05)
        runtime.stopping.set()
        await task

    asyncio.run(exercise())
    assert len(runtime.client.events) == 1
    assert runtime.client.events[0][0] == "authoring_activity"


def test_chat_policy_gates_stages_without_redeclaring_stage_tools(tmp_path):
    policy_path = tmp_path / "policy.yaml"
    policy_path.write_text(
        """schema_version: 1
harness_chat:
  enabled: true
  stages:
    run:
      enabled: true
  lifecycle:
    request_user_input: true
    interrupt_response: true
""",
        encoding="utf-8",
    )
    policy = load_chat_policy(policy_path)

    async def handler(_args):
        return {"content": []}

    spec = SessionSpec(
        system_prompt="run",
        servers={
            "run": ToolServer(
                name="run",
                tools=[
                    ToolSpec("read_results", "read", {}, handler),
                    ToolSpec("run_simulation", "run", {}, handler),
                ],
            ),
            "flow": ToolServer(
                name="flow",
                tools=[ToolSpec("route_to_stage", "route", {}, handler)],
            ),
        },
        builtins=("Read", "AskUserQuestion"),
        ask=handler,
    )
    filtered = apply_chat_policy(spec, stage="run", policy=policy)
    assert filtered.granted() == [
        "Read",
        "AskUserQuestion",
        "mcp__run__read_results",
        "mcp__run__run_simulation",
        "mcp__flow__route_to_stage",
    ]


def test_a_disabled_stage_gets_no_workers_either(tmp_path):
    from fi.alk.harness.backends import WorkerSpec

    policy_path = tmp_path / "policy.yaml"
    policy_path.write_text(
        """schema_version: 1
harness_chat:
  enabled: true
  stages:
    run:
      enabled: false
""",
        encoding="utf-8",
    )
    policy = load_chat_policy(policy_path)

    async def handler(_args):
        return {"content": []}

    tools = ToolServer(name="run", tools=[ToolSpec("run_simulation", "run", {}, handler)])
    spec = SessionSpec(
        system_prompt="run",
        servers={"run": tools},
        builtins=("Read",),
        workers={"runner": WorkerSpec(description="runs", instructions="run", servers={"run": tools})},
    )

    filtered = apply_chat_policy(spec, stage="run", policy=policy)

    # A worker brings its own tools, so keeping it would leave the stage able to act.
    assert filtered.granted_anywhere() == []
    assert filtered.workers == {}


def test_chat_policy_keeps_the_folder_a_stage_and_its_workers_read(tmp_path):
    from fi.alk.harness.backends import WorkerSpec

    policy_path = tmp_path / "policy.yaml"
    policy_path.write_text(
        """schema_version: 1
harness_chat:
  enabled: true
  stages:
    builder:
      enabled: true
""",
        encoding="utf-8",
    )
    policy = load_chat_policy(policy_path)
    reader = WorkerSpec(
        description="reads", instructions="read", builtins=("Read",), read_root="/src"
    )
    spec = SessionSpec(
        system_prompt="build",
        builtins=("Read",),
        workers={"reader": reader},
        read_root="/src",
    )

    # A file call reads no further once the policy applies, enabled or not.
    kept = apply_chat_policy(spec, stage="builder", policy=policy)
    assert kept.read_root == "/src"
    assert kept.workers["reader"].read_root == "/src"
    assert apply_chat_policy(spec, stage="run", policy=policy).read_root == "/src"


def test_chat_policy_rejects_unknown_stages(tmp_path):
    policy_path = tmp_path / "policy.yaml"
    policy_path.write_text(
        """schema_version: 1
harness_chat:
  enabled: true
  stages:
    invent:
      enabled: true
""",
        encoding="utf-8",
    )
    with pytest.raises(ChatPolicyError, match="unknown hosted chat stages"):
        load_chat_policy(policy_path)


class QuestionClient:
    def __init__(self, reply: str = "app/api.py", answered_by: str = "") -> None:
        self.reply = reply
        self.answered_by = answered_by
        self.capabilities = _capabilities()
        self.turn_context = self.capabilities.turn_context
        self.command_watermark = 0
        self.events: list[dict[str, Any]] = []

    async def emit(self, kind: str, **kwargs):
        self.events.append({"kind": kind, **kwargs})
        return self.events[-1]

    async def commands(self):
        question = next(
            event for event in self.events if event["kind"] == "question_requested"
        )
        return [
            {
                "sequence": 2,
                "message_id": "answer-1",
                "kind": "user_response",
                "payload": {
                    "content": self.reply,
                    **({"answered_by": self.answered_by} if self.answered_by else {}),
                    "reply_to": question["message_id"],
                },
            }
        ]

    async def checkpoint(self, workspace: Path):
        del workspace
        return {"digest": "sha256:" + "0" * 64, "size": 0}


def test_blocking_question_waits_for_matching_conversation_response(tmp_path):
    policy_path = tmp_path / "policy.yaml"
    policy_path.write_text(
        """schema_version: 1
harness_chat:
  enabled: true
  stages:
    reception:
      enabled: true
  lifecycle:
    request_user_input: true
    interrupt_response: true
""",
        encoding="utf-8",
    )
    client = QuestionClient()
    runtime = HostedChatRuntime(
        client=client,  # type: ignore[arg-type]
        policy=load_chat_policy(policy_path),
        workspace=tmp_path,
        source=tmp_path,
        job={"metadata": {"agent_name": "demo"}, "scenario_count": 1},
    )
    result = asyncio.run(
        runtime._ask(
            "AskUserQuestion",
            {"question": "Which entrypoint?", "options": ["app/api.py", "worker.py"]},
            None,
        )
    )
    assert result == {
        "content": [{"type": "text", "text": "app/api.py"}],
        "is_error": False,
    }
    question = client.events[0]
    assert question["kind"] == "question_requested"
    assert question["payload"]["options"] == ["app/api.py", "worker.py"]


def test_hosted_design_approval_emits_the_saved_structured_proposal(tmp_path):
    from fi.alk.harness.design.workspace import Proposal, open_design, save_design

    design = open_design(tmp_path, name="returns")
    proposal = Proposal(
        one_liner="Returns",
        summary="Handle returns.",
        use_cases=["Refund"],
        tools=["Look up an order"],
        rules=["Require approval"],
        modality="voice",
        modality_reason="you wrote 'callers'",
    )
    save_design(tmp_path, design.model_copy(update={"pending_proposal": proposal}))
    policy_path = tmp_path / "policy.yaml"
    policy_path.write_text(
        "schema_version: 1\nharness_chat:\n  enabled: true\n  lifecycle:\n    request_user_input: true\n"
    )
    client = QuestionClient()
    runtime = HostedChatRuntime(
        client=client,
        policy=load_chat_policy(policy_path),
        workspace=tmp_path,
        source=tmp_path,
        job={"metadata": {"design": {}}},
    )
    asyncio.run(
        runtime._approve_design("Approve?", [{"id": "approve", "label": "Build this"}])
    )
    event = next(
        event for event in client.events if event["kind"] == "question_requested"
    )
    assert event["payload"]["design_proposal"] == proposal.model_dump()
    assert event["payload"]["design_proposal"]["modality"] == "voice"
    assert event["payload"]["design_proposal"]["modality_reason"] == "you wrote 'callers'"


@pytest.mark.parametrize("status", [400, 409, None])
def test_only_a_platform_that_lacks_question_answered_may_refuse_it(tmp_path, status):
    from fi.alk.harness.hosted_conversation import ConversationTransportError

    class Platform(QuestionClient):
        async def emit(self, kind, **kwargs):
            if kind == "question_answered":
                raise ConversationTransportError("refused", status=status)
            return await super().emit(kind, **kwargs)

    policy_path = tmp_path / "policy.yaml"
    policy_path.write_text(
        """schema_version: 1
harness_chat:
  enabled: true
  stages:
    reception:
      enabled: true
  lifecycle:
    request_user_input: true
    interrupt_response: true
""",
        encoding="utf-8",
    )
    runtime = HostedChatRuntime(
        client=Platform(),  # type: ignore[arg-type]
        policy=load_chat_policy(policy_path),
        workspace=tmp_path,
        source=tmp_path,
        job={"metadata": {"agent_name": "demo"}, "scenario_count": 1},
    )
    asked = runtime._ask("AskUserQuestion", {"question": "Which entrypoint?"}, None)

    if status == 400:
        assert asyncio.run(asked)["content"][0]["text"] == "app/api.py"
    else:
        with pytest.raises(ConversationTransportError):
            asyncio.run(asked)


def test_the_adaptation_approval_carries_its_review_as_data(tmp_path):
    policy_path = tmp_path / "policy.yaml"
    policy_path.write_text(
        """schema_version: 1
harness_chat:
  enabled: true
  stages:
    reception:
      enabled: true
  lifecycle:
    request_user_input: true
    interrupt_response: true
""",
        encoding="utf-8",
    )
    # Typed, not picked: code reads the answer as it was given.
    client = QuestionClient("yes", "typed")
    runtime = HostedChatRuntime(
        client=client,  # type: ignore[arg-type]
        policy=load_chat_policy(policy_path),
        workspace=tmp_path,
        source=tmp_path,
        job={"metadata": {"agent_name": "demo"}, "scenario_count": 1},
    )
    data = {"mapped": [], "unscorable": [], "total": 1, "scorable": 1}
    runtime.workbench = SimpleNamespace(approval_data=lambda: data)
    answer = asyncio.run(runtime._approve("Use this binding?", ["yes", "no"]))
    assert answer == "yes"
    assert client.events[0]["payload"] == {
        "prompt": "Use this binding?",
        "options": ["yes", "no"],
        "data": data,
    }
    # A question the model asks never carries data, whatever its input says.
    client.events.clear()
    (tmp_path / ".futureagi-pending-question.json").unlink(missing_ok=True)
    asyncio.run(
        runtime._ask("AskUserQuestion", {"question": "Which?", "data": data}, None)
    )
    assert "data" not in client.events[0]["payload"]


def test_typed_text_sent_while_a_question_is_open_reaches_the_model_as_possibly_a_new_request(tmp_path):
    """The live shape: asked how to restore one case, the person typed a request about another; the chat sent it as
    the answer, and the builder took it as one."""
    policy_path = tmp_path / "policy.yaml"
    policy_path.write_text(
        """schema_version: 1
harness_chat:
  enabled: true
  stages:
    reception:
      enabled: true
  lifecycle:
    request_user_input: true
""",
        encoding="utf-8",
    )
    typed = "Bring back the scenario that was deleted a few versions ago"
    asked = [
        {
            "question": "How would you like to restore it?",
            "options": [{"label": "Exactly as it was", "description": "its history stays"}, {"label": "As a copy"}],
        }
    ]

    def reply(content, answered_by="", questions=asked):
        runtime = HostedChatRuntime(
            client=QuestionClient(content, answered_by),  # type: ignore[arg-type]
            policy=load_chat_policy(policy_path),
            workspace=tmp_path,
            source=tmp_path,
            job={"metadata": {"agent_name": "demo"}, "scenario_count": 1},
        )
        result = asyncio.run(runtime._ask("AskUserQuestion", {"questions": questions}, None))
        return result.updated_input["answers"][questions[0]["question"]]

    # The chat records how the reply reached it. Typed into the message box while options were offered: said so.
    framed = reply(typed, "typed")
    assert typed in framed and "instead of picking one of the options" in framed and "different request" in framed
    # Typed text that happens to read like an option is still typed: the words are never compared.
    assert "instead of picking one of the options" in reply("Exactly as it was", "typed")
    # Picked from the question's options, one or several, in any wording or language: as it is.
    assert reply("Exactly as it was", "picked") == "Exactly as it was"
    assert reply("Exactly as it was, As a copy", "picked") == "Exactly as it was, As a copy"
    assert reply("जैसा था वैसा ही", "picked") == "जैसा था वैसा ही"
    # A client that records nothing (an older page, the CLI) is taken at its word.
    assert reply(typed) == typed
    # A question with no options can only be answered by typing.
    open_question = [{"question": "Which file starts the agent?"}]
    assert reply("app/api.py", "typed", open_question) == "app/api.py"


def test_runtime_reuses_warm_state_and_does_not_reexecute_cold_replays(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("ALK_HARNESS", "vertex-gemini")
    monkeypatch.setenv("ALK_GOOGLE_ADK_EXPLICITLY_APPROVED_BY_USER", "1")
    policy_path = tmp_path / "policy.yaml"
    policy_path.write_text(
        """schema_version: 1
harness_chat:
  enabled: true
  stages:
    reception:
      enabled: true
""",
        encoding="utf-8",
    )

    class TurnClient:
        def __init__(self):
            self.capabilities = _capabilities()
            self.turn_context = self.capabilities.turn_context
            self.command_watermark = 0
            self.events = []
            self.checkpoints = 0

        async def emit(self, kind, **kwargs):
            self.events.append({"kind": kind, **kwargs})
            acknowledged = kwargs.get("acknowledge_through")
            if acknowledged is not None:
                self.command_watermark = max(self.command_watermark, acknowledged)
            return self.events[-1]

        async def checkpoint(self, workspace):
            assert workspace == tmp_path
            self.checkpoints += 1
            return {
                "digest": f"sha256:{self.checkpoints:064x}",
                "size": self.checkpoints,
            }

    class TurnConversation:
        stage = None
        stage_name = "run"

        def __init__(self):
            self.messages = []
            self.resumed = []

        async def say(self, message, receive):
            self.messages.append(message)
            receive(
                RuntimeEvent(
                    kind="text",
                    text=f"Reply to {message}",
                    detail={"stage": "run", "invocation_id": f"reply-{message}"},
                )
            )

        async def resume(self, invocation_id, receive):
            self.resumed.append(invocation_id)
            receive(
                RuntimeEvent(
                    kind="text",
                    text="Resumed reply",
                    detail={"stage": "run", "invocation_id": invocation_id},
                )
            )

        async def close(self):
            return None

    def command(sequence, content):
        return {
            "sequence": sequence,
            "message_id": f"message-{sequence}",
            "kind": "user_message",
            "payload": {"content": content},
        }

    warm_client = TurnClient()
    warm_runtime = HostedChatRuntime(
        client=warm_client,  # type: ignore[arg-type]
        policy=load_chat_policy(policy_path),
        workspace=tmp_path,
        source=tmp_path,
        job={"metadata": {"agent_name": "demo"}, "scenario_count": 1},
    )
    warm_conversation = TurnConversation()
    warm_runtime.conversation = warm_conversation  # type: ignore[assignment]

    async def exercise_warm_turns():
        await warm_runtime._handle(command(1, "first"))
        await warm_runtime._handle(command(2, "second"))

    asyncio.run(exercise_warm_turns())
    assert warm_conversation.messages == ["first", "second"]
    assert warm_client.command_watermark == 2
    assert warm_client.checkpoints == 4
    assert [event["kind"] for event in warm_client.events].count(
        "assistant_message"
    ) == 2

    cold_client = TurnClient()
    cold_runtime = HostedChatRuntime(
        client=cold_client,  # type: ignore[arg-type]
        policy=load_chat_policy(policy_path),
        workspace=tmp_path,
        source=tmp_path,
        job={"metadata": {"agent_name": "demo"}, "scenario_count": 1},
    )
    cold_conversation = TurnConversation()
    cold_runtime.conversation = cold_conversation  # type: ignore[assignment]
    asyncio.run(cold_runtime._handle(command(1, "first")))

    assert cold_conversation.messages == []
    assert cold_client.command_watermark == 1
    assert cold_client.events == [
        {
            "kind": "turn_completed",
            "stage": "run",
            "payload": {
                "command_message_id": "message-1",
                "outcome": "success",
                "usage": {
                    "tokens_in": 0,
                    "tokens_out": 0,
                    "tokens_cached": 0,
                    "usd": 0.0,
                    "unpriced_turns": 0,
                    "models": [],
                },
                "replayed": True,
            },
            "acknowledge_through": 1,
        }
    ]

    journal_path = tmp_path / ".futureagi-conversation.json"
    journal = json.loads(journal_path.read_text(encoding="utf-8"))
    journal["message-3"] = "started"
    journal_path.write_text(json.dumps(journal), encoding="utf-8")
    resumed_client = TurnClient()
    resumed_client.turn_context["active_invocation_id"] = "provider-invocation-3"
    resumed_runtime = HostedChatRuntime(
        client=resumed_client,  # type: ignore[arg-type]
        policy=load_chat_policy(policy_path),
        workspace=tmp_path,
        source=tmp_path,
        job={"metadata": {"agent_name": "demo"}, "scenario_count": 1},
    )
    resumed_conversation = TurnConversation()
    resumed_runtime.conversation = resumed_conversation  # type: ignore[assignment]
    asyncio.run(resumed_runtime._handle(command(3, "third")))
    assert resumed_conversation.messages == []
    assert resumed_conversation.resumed == ["provider-invocation-3"]
    assert resumed_client.command_watermark == 3


def test_interrupt_stops_the_active_turn_and_acknowledges_control(tmp_path):
    policy_path = tmp_path / "policy.yaml"
    policy_path.write_text(
        """schema_version: 1
harness_chat:
  enabled: true
  stages:
    reception:
      enabled: true
""",
        encoding="utf-8",
    )

    class InterruptClient:
        def __init__(self):
            self.capabilities = _capabilities()
            self.turn_context = self.capabilities.turn_context
            self.command_watermark = 0
            self.events = []

        async def commands(self):
            return [
                {
                    "sequence": 2,
                    "message_id": "interrupt-2",
                    "kind": "interrupt",
                    "payload": {},
                }
            ]

        async def emit(self, kind, **kwargs):
            self.events.append({"kind": kind, **kwargs})
            acknowledged = kwargs.get("acknowledge_through")
            if acknowledged is not None:
                self.command_watermark = max(self.command_watermark, acknowledged)
            return self.events[-1]

        async def checkpoint(self, workspace):
            assert workspace == tmp_path
            return {"digest": "sha256:" + "0" * 64, "size": 0}

    class InterruptibleConversation:
        stage = None
        stage_name = "run"

        def __init__(self):
            self.closed = False

        async def say(self, _message, receive):
            receive(
                RuntimeEvent(
                    kind="text",
                    text="Working",
                    detail={"stage": "run", "invocation_id": "active-turn"},
                )
            )
            await asyncio.Event().wait()

        async def close(self):
            self.closed = True

    client = InterruptClient()
    runtime = HostedChatRuntime(
        client=client,  # type: ignore[arg-type]
        policy=load_chat_policy(policy_path),
        workspace=tmp_path,
        source=tmp_path,
        job={"metadata": {"agent_name": "demo"}, "scenario_count": 1},
    )
    conversation = InterruptibleConversation()
    runtime.conversation = conversation  # type: ignore[assignment]
    asyncio.run(
        runtime._handle(
            {
                "sequence": 1,
                "message_id": "message-1",
                "kind": "user_message",
                "payload": {"content": "Run the suite"},
            }
        )
    )

    assert conversation.closed
    assert client.command_watermark == 2
    assert any(event["kind"] == "turn_interrupted" for event in client.events)
    completed = client.events[-1]
    assert completed["kind"] == "turn_completed"
    assert completed["payload"]["outcome"] == "interrupted"


def test_answer_does_not_acknowledge_queued_followup(tmp_path, monkeypatch):
    monkeypatch.setenv("ALK_HARNESS", "claude")
    policy_path = tmp_path / "policy.yaml"
    policy_path.write_text(
        "schema_version: 1\nharness_chat:\n  enabled: true\n"
        "  stages:\n    reception:\n      enabled: true\n"
    )

    class QueuedClient(QuestionClient):
        async def commands(self):
            answer = (await super().commands())[0]
            answer["sequence"] = 4
            return [
                {
                    "sequence": 2,
                    "message_id": "followup",
                    "kind": "user_message",
                    "payload": {"content": "Explain the scenario"},
                },
                answer,
            ]

    client = QueuedClient()
    runtime = HostedChatRuntime(
        client=client,
        policy=load_chat_policy(policy_path),
        workspace=tmp_path,
        source=tmp_path,
        job={},
    )
    runtime._turn_acknowledged_through = 1
    result = asyncio.run(
        runtime._ask("AskUserQuestion", {"question": "Which file?"}, None)
    )
    assert result["content"][0]["text"] == "app/api.py"
    assert runtime._turn_acknowledged_through == 1
    asyncio.run(runtime._handle((asyncio.run(client.commands()))[-1]))
    assert client.events[-1]["acknowledge_through"] == 4


@pytest.mark.parametrize("status", [400, 401, 403, 404, 409, 422])
def test_definite_conversation_errors_do_not_retry(status, monkeypatch):
    from types import SimpleNamespace
    from fi.alk.harness.hosted_conversation import ConversationTransportError

    class Transport:
        calls = 0

        def request(self, *args, **kwargs):
            self.calls += 1
            return SimpleNamespace(status_code=status, body={})

    async def unexpected_sleep(_delay):
        pytest.fail("A definite error must not be retried")

    monkeypatch.setattr(asyncio, "sleep", unexpected_sleep)
    transport = Transport()
    client = ConversationClient(_capabilities(), transport=transport)
    with pytest.raises(ConversationTransportError, match=f"HTTP {status}") as refused:
        asyncio.run(client._request("GET", client.capabilities.endpoints.commands))
    assert transport.calls == 1
    assert refused.value.status == status


class _RefusedLeaseTransport:
    """The platform refusing the conversation's lease on every call, counting what was sent."""

    def __init__(self) -> None:
        self.calls = 0

    def request(self, *args, **kwargs):
        del args, kwargs
        self.calls += 1
        return SimpleNamespace(
            status_code=401,
            body={"code": "conversation_lease_expired", "detail": "conversation lease expired"},
        )


def test_a_refused_lease_sends_no_further_requests(tmp_path):
    from fi.alk.harness.hosted_conversation import ConversationLeaseEnded

    transport = _RefusedLeaseTransport()
    client = ConversationClient(_capabilities(), transport=transport)

    async def exercise():
        with pytest.raises(ConversationLeaseEnded, match="HTTP 401") as refused:
            await client.commands()
        assert refused.value.status == 401
        with pytest.raises(ConversationLeaseEnded):
            await client.commands()
        with pytest.raises(ConversationLeaseEnded):
            await client.emit("authoring_activity")
        with pytest.raises(ConversationLeaseEnded):
            await client.checkpoint(tmp_path)

    asyncio.run(exercise())
    assert transport.calls == 1


def test_a_turn_stops_polling_for_commands_once_the_lease_is_refused():
    from fi.alk.harness.hosted_conversation import ConversationLeaseEnded

    transport = _RefusedLeaseTransport()
    runtime = object.__new__(HostedChatRuntime)
    runtime.client = ConversationClient(_capabilities(), transport=transport)
    cancelled = []

    async def endless_turn():
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.append(True)
            raise

    async def exercise():
        # Before, the refusal was swallowed and the commands endpoint polled every half second.
        with pytest.raises(ConversationLeaseEnded):
            await asyncio.wait_for(
                runtime._turn_until_interrupted(endless_turn(), command_sequence=0),
                timeout=5,
            )

    asyncio.run(exercise())
    assert transport.calls == 1
    assert cancelled == [True]


def test_authoring_activity_pump_stops_once_the_lease_is_refused(tmp_path):
    events_path = tmp_path / "harness-events.jsonl"
    transport = _RefusedLeaseTransport()
    runtime = object.__new__(HostedChatRuntime)
    runtime.workspace = tmp_path
    runtime.client = ConversationClient(_capabilities(), transport=transport)
    runtime.stopping = asyncio.Event()

    async def exercise():
        task = asyncio.create_task(runtime._pump_authoring_activity())
        await asyncio.sleep(0)
        events_path.write_text(
            json.dumps({"event_type": "harness.stage.done", "payload": {"stage": "run"}}) + "\n",
            encoding="utf-8",
        )
        # Before, the line was sent again every half second for as long as the process lived.
        await asyncio.wait_for(task, timeout=5)

    asyncio.run(exercise())
    assert transport.calls == 1
    assert not runtime.stopping.is_set()


def test_a_request_backing_off_sends_nothing_once_another_call_is_refused(monkeypatch):
    from fi.alk.harness.hosted_conversation import ConversationLeaseEnded

    class Transport:
        def __init__(self) -> None:
            self.methods: list[str] = []

        def request(self, method, *args, **kwargs):
            del args, kwargs
            self.methods.append(method)
            # The first call finds the platform unavailable; every later one is refused.
            status = 503 if len(self.methods) == 1 else 401
            return SimpleNamespace(status_code=status, body={})

    transport = Transport()
    client = ConversationClient(_capabilities(), transport=transport)

    async def another_call_is_refused(_delay):
        # While the event waits to be sent again, the turn's command poll is refused.
        with pytest.raises(ConversationLeaseEnded):
            await client.commands()

    monkeypatch.setattr(asyncio, "sleep", another_call_is_refused)

    async def exercise():
        with pytest.raises(ConversationLeaseEnded):
            await client.emit("tool_started")

    asyncio.run(exercise())
    # Before, the waiting event was sent once more after the refusal.
    assert transport.methods == ["POST", "GET"]


def test_a_checkpoint_packed_while_the_lease_was_refused_is_not_sent(tmp_path, monkeypatch):
    from fi.alk.harness import hosted_conversation
    from fi.alk.harness.hosted_conversation import ConversationLeaseEnded

    transport = _RefusedLeaseTransport()
    client = ConversationClient(_capabilities(), transport=transport)

    def pack_while_another_call_is_refused(_workspace):
        client._end_lease("conversation endpoint returned HTTP 401")
        return b"archive"

    monkeypatch.setattr(
        hosted_conversation, "_workspace_archive", pack_while_another_call_is_refused
    )
    with pytest.raises(ConversationLeaseEnded):
        asyncio.run(client.checkpoint(tmp_path))
    # Before, the packed workspace was still sent after the refusal.
    assert transport.calls == 0


def test_events_queued_after_the_lease_ended_are_dropped_without_tracebacks(
    monkeypatch, capsys
):
    from fi.alk.harness import hosted_chat_entrypoint
    from fi.alk.harness.hosted_conversation import ConversationLeaseEnded

    class HeldUntilFlush:
        """Holds every delta until the message ends, so the closing flush sends it."""

        def feed(self, _text):
            return ""

        def flush(self):
            return "held text"

    monkeypatch.setattr(hosted_chat_entrypoint, "_DeltaCleaner", HeldUntilFlush)
    transport = _RefusedLeaseTransport()
    runtime = object.__new__(HostedChatRuntime)
    runtime.client = ConversationClient(_capabilities(), transport=transport)
    runtime.conversation = SimpleNamespace(stage_name="run")
    runtime._unoffered_calls = set()
    runtime._tool_names = {}
    emitted_text: list[str] = []
    turn_failures: list[str] = []

    async def exercise():
        with pytest.raises(ConversationLeaseEnded):
            await runtime.client.commands()
        queue: asyncio.Queue[RuntimeEvent | None] = asyncio.Queue()
        for event in (
            RuntimeEvent(kind="text", text="Working", detail={"stage": "run"}),
            RuntimeEvent(kind="result", text="ok", detail={"stage": "run", "call_id": "call-1"}),
            RuntimeEvent(kind="artifact", detail={"stage": "run", "path": "report.md"}),
            RuntimeEvent(
                kind="done", detail={"stage": "run", "outcome": "failed", "error": "stage failed"}
            ),
            None,
        ):
            queue.put_nowait(event)
        await asyncio.wait_for(
            runtime._pump_events(
                queue,
                assistant_message_id="assistant-1",
                fallback_invocation_id="invocation-1",
                emitted_text=emitted_text,
                turn_failures=turn_failures,
            ),
            timeout=5,
        )
        await asyncio.wait_for(queue.join(), timeout=1)

    asyncio.run(exercise())
    # Before, each refused event, and the closing flush, printed a full traceback.
    assert "Traceback" not in capsys.readouterr().err
    assert transport.calls == 1
    # What the turn said and whether it failed are still recorded.
    assert emitted_text == ["Working"]
    assert turn_failures == ["stage failed"]


def test_unavailable_requests_stop_before_platform_stale_window(monkeypatch):
    from types import SimpleNamespace
    from fi.alk.harness.hosted_conversation import ConversationTransportError

    clock = [0.0]
    timeouts = []

    class Transport:
        def request(self, *args, timeout, **kwargs):
            timeouts.append(timeout)
            clock[0] += timeout
            return SimpleNamespace(status_code=503, body={})

    async def exercise():
        loop = asyncio.get_running_loop()
        monkeypatch.setattr(loop, "time", lambda: clock[0])

        async def sleep(delay):
            clock[0] += delay

        monkeypatch.setattr(asyncio, "sleep", sleep)
        client = ConversationClient(_capabilities(), transport=Transport())
        with pytest.raises(ConversationTransportError, match="remained unavailable"):
            await client._request("GET", client.capabilities.endpoints.commands)

    asyncio.run(exercise())
    assert 35 < clock[0] <= 60
    assert timeouts[-1] < timeouts[0]


def test_request_retries_with_full_jitter_backoff(monkeypatch):
    from types import SimpleNamespace

    clock = [0.0]
    sleeps = []
    calls = [0]

    class Transport:
        def request(self, *args, **kwargs):
            calls[0] += 1
            if calls[0] <= 6:
                return SimpleNamespace(status_code=503, body={}, headers={})
            return SimpleNamespace(status_code=200, body={"ok": True}, headers={})

    async def exercise():
        loop = asyncio.get_running_loop()
        monkeypatch.setattr(loop, "time", lambda: clock[0])

        async def sleep(delay):
            sleeps.append(delay)
            clock[0] += delay

        monkeypatch.setattr(asyncio, "sleep", sleep)
        client = ConversationClient(
            _capabilities(), transport=Transport(), rng=lambda: 0.5
        )
        return await client._request("GET", client.capabilities.endpoints.commands)

    result = asyncio.run(exercise())
    assert result == {"ok": True}
    assert sleeps == [0.125, 0.25, 0.5, 1.0, 2.0, 2.5]


def test_request_honors_retry_after_header_and_clamps_to_cap(monkeypatch):
    from types import SimpleNamespace

    clock = [0.0]
    sleeps = []
    responses = iter(
        [
            SimpleNamespace(status_code=429, body={}, headers={"Retry-After": "3"}),
            SimpleNamespace(status_code=429, body={}, headers={"retry-after": "120"}),
            SimpleNamespace(status_code=429, body={}, headers={"Retry-After": "-5"}),
            SimpleNamespace(status_code=429, body={}, headers={"Retry-After": "bad"}),
            SimpleNamespace(status_code=200, body={"ok": True}, headers={}),
        ]
    )

    class Transport:
        def request(self, *args, **kwargs):
            return next(responses)

    async def exercise():
        loop = asyncio.get_running_loop()
        monkeypatch.setattr(loop, "time", lambda: clock[0])

        async def sleep(delay):
            sleeps.append(delay)
            clock[0] += delay

        monkeypatch.setattr(asyncio, "sleep", sleep)
        client = ConversationClient(
            _capabilities(), transport=Transport(), rng=lambda: 0.5
        )
        return await client._request("GET", client.capabilities.endpoints.commands)

    result = asyncio.run(exercise())
    assert result == {"ok": True}
    # Attempts 1 & 2 honor Retry-After (3.0 and clamped 5.0);
    # attempts 3 & 4 ignore invalid/negative Retry-After and fall back to jittered backoff.
    assert sleeps == [3.0, 5.0, 0.5, 1.0]


def test_request_stops_when_retry_after_exceeds_remaining_budget(monkeypatch):
    from types import SimpleNamespace
    from fi.alk.harness.hosted_conversation import ConversationTransportError

    clock = [0.0]
    sleeps = []

    class Transport:
        def request(self, *args, **kwargs):
            clock[0] += 58.0
            return SimpleNamespace(status_code=429, body={}, headers={"Retry-After": "4"})

    async def exercise():
        loop = asyncio.get_running_loop()
        monkeypatch.setattr(loop, "time", lambda: clock[0])

        async def sleep(delay):
            sleeps.append(delay)
            clock[0] += delay

        monkeypatch.setattr(asyncio, "sleep", sleep)
        client = ConversationClient(
            _capabilities(), transport=Transport(), rng=lambda: 0.5
        )
        with pytest.raises(ConversationTransportError, match="429"):
            await client._request("GET", client.capabilities.endpoints.commands)

    asyncio.run(exercise())
    assert sleeps == []


def test_carrying_on_a_build_restates_how_many_scenarios_it_was_asked_for(tmp_path):
    from fi.alk.harness.hosted_chat_entrypoint import HostedChatRuntime

    runtime = object.__new__(HostedChatRuntime)
    runtime.workspace = tmp_path
    runtime.job = {"scenario_count": 60}
    runtime.client = type(
        "Client", (), {"turn_context": {"capabilities": {"control_only": True}}, "command_watermark": 3}
    )()
    runtime._last_progress, runtime._idle_turns, runtime._opened_with = None, 0, None
    runtime._failed_turns, runtime._partial_turns, runtime._retry_at = 0, 0, 0.0
    runtime._what_exists = lambda: (True, False)
    runtime._after_saved = lambda: None
    handled = []

    async def handle(command):
        handled.append(command["payload"]["content"])

    runtime._handle = handle

    assert asyncio.run(runtime._carry_on())
    assert "with 60 scenarios" in handled[0]
    assert "call finish_build" in handled[0]


def test_idle_finished_design_is_sealed_instead_of_left_running(tmp_path, monkeypatch):
    runtime = object.__new__(HostedChatRuntime)
    runtime.workspace = tmp_path
    runtime.job = {}
    runtime._asking = False
    runtime._last_progress = ("suite", 0)
    runtime._idle_turns = 3

    class Tools:
        reopen = False
        done = False

        async def finish_design(self, _args):
            self.done = True

    runtime.design_tools = Tools()
    monkeypatch.setattr(
        "fi.alk.harness.design.workspace.load_design",
        lambda _workspace: SimpleNamespace(stage="suite"),
    )

    assert asyncio.run(runtime._carry_on_designing())
    assert runtime.design_tools.done


def test_design_at_requested_scenario_count_is_sealed_before_another_model_turn(
    tmp_path, monkeypatch
):
    runtime = object.__new__(HostedChatRuntime)
    runtime.workspace = tmp_path
    runtime.job = {"scenario_count": 2}
    runtime._asking = False
    runtime._last_progress = None
    runtime._idle_turns = 0
    for name in ("one", "two"):
        scenario = tmp_path / "scenarios" / name
        scenario.mkdir(parents=True)
        (scenario / "scenario.json").write_text("{}", encoding="utf-8")

    class Tools:
        reopen = False
        done = False

        async def finish_design(self, _args):
            self.done = True

    runtime.design_tools = Tools()
    handled = []
    runtime._handle = handled.append
    monkeypatch.setattr(
        "fi.alk.harness.design.workspace.load_design",
        lambda _workspace: SimpleNamespace(stage="suite"),
    )

    assert asyncio.run(runtime._carry_on_designing())
    assert runtime.design_tools.done
    assert handled == []


def test_inherited_scenario_count_carries_seal_failure_to_builder(tmp_path, monkeypatch):
    runtime = object.__new__(HostedChatRuntime)
    runtime.workspace = tmp_path
    runtime.job = {"scenario_count": 1}
    runtime.client = SimpleNamespace(command_watermark=1)
    runtime._asking = False
    runtime._last_progress, runtime._idle_turns = None, 0
    scenario = tmp_path / "scenarios" / "inherited"
    scenario.mkdir(parents=True)
    (scenario / "scenario.json").write_text("{}", encoding="utf-8")

    class Tools:
        reopen = False
        done = False

        async def finish_design(self, _args):
            return {"content": [{"text": "Prove the six missing approved source cases."}]}

    runtime.design_tools = Tools()
    handled = []
    async def handle(command):
        handled.append(command["payload"]["content"])
    runtime._handle = handle
    monkeypatch.setattr("fi.alk.harness.design.workspace.load_design",
                        lambda _workspace: SimpleNamespace(stage="suite"))
    assert asyncio.run(runtime._carry_on_designing())
    assert "six missing approved source cases" in handled[0]


def test_open_for_building_passes_subfolder(tmp_path, monkeypatch):
    policy_path = tmp_path / "policy.yaml"
    policy_path.write_text(
        "schema_version: 1\nharness_chat:\n  enabled: true\n", encoding="utf-8"
    )
    source = tmp_path / "source"
    (source / "agents" / "a").mkdir(parents=True)
    (source / "agents" / "a" / "agent.py").write_text("x = 1\n")
    (source / "agents" / "b").mkdir()
    (source / "agents" / "b" / "agent.py").write_text("x = 2\n")
    opened: dict[str, Any] = {}
    monkeypatch.setattr(
        "fi.alk.harness.builder.open_for_building",
        lambda contract, **kwargs: opened.update(kwargs),
    )
    monkeypatch.setattr(HostedChatRuntime, "_builder_platform_server", lambda self: None)
    monkeypatch.setattr(HostedChatRuntime, "_hosted_prompt", lambda self: "")
    runtime = HostedChatRuntime(
        client=SimpleNamespace(turn_context={}),  # type: ignore[arg-type]
        policy=load_chat_policy(policy_path),
        workspace=tmp_path,
        source=source,
        # A job that doesn't validate, as when the platform sends a field this build doesn't know.
        job={
            "metadata": {"agent_name": "demo"},
            "scenario_count": 1,
            "source": {"kind": "github", "subfolder": "agents/a"},
        },
    )

    runtime._open_for_building(None)

    assert opened["source"].subfolder == "agents/a"
    briefing = opened["source"].briefing()
    assert "agents/a/agent.py" in briefing and "agents/b/agent.py" not in briefing


def test_nudge_world_checks_cite_only_the_recorded_folder(tmp_path):
    from fi.alk.harness.backends import SessionSpec, tool, tool_server
    from fi.alk.harness.world.tools import WORLD_SERVER

    policy_path = tmp_path / "policy.yaml"
    policy_path.write_text(
        "schema_version: 1\nharness_chat:\n  enabled: true\n", encoding="utf-8"
    )
    source = tmp_path / "source"
    for name in ("a", "b"):
        (source / "agents" / name).mkdir(parents=True)
        (source / "agents" / name / "seed.sql").write_text(
            "INSERT INTO menu VALUES ('fries');\n"
        )
    workspace = tmp_path / "work"
    workspace.mkdir()
    (workspace / "contract.json").write_text(
        json.dumps(
            {"agent": "demo", "runtime": {"source_subfolder": "agents/a", "workdir": "agents/a"}}
        ),
        encoding="utf-8",
    )
    runtime = HostedChatRuntime(
        client=SimpleNamespace(turn_context={}),  # type: ignore[arg-type]
        policy=load_chat_policy(policy_path),
        workspace=workspace,
        source=source,
        job={"metadata": {"agent_name": "demo"}, "scenario_count": 1},
    )
    runtime._nudge = {"nudge_id": "n1", "stage": "environment"}

    @tool("add_world_check", "Add one check.", {})
    async def add_world_check(args: dict) -> dict:
        return {"content": []}

    configured: list[SessionSpec] = []
    stage = SimpleNamespace(
        spec=SessionSpec(
            system_prompt="",
            servers={WORLD_SERVER: tool_server(name=WORLD_SERVER, tools=[add_world_check])},
        ),
        kept=None,
        configure=configured.append,
    )

    runtime._nudge_tools(stage, None)  # type: ignore[arg-type]

    check = next(one for one in configured[0].servers[WORLD_SERVER].tools)

    def cite(path: str) -> dict:
        return asyncio.run(
            check.handler(
                {
                    "name": "menu",
                    "code": "def check(world): return None",
                    "source_path": path,
                    "source_quote": "INSERT INTO menu VALUES ('fries');",
                }
            )
        )

    assert cite("agents/b/seed.sql").get("is_error")
    assert not cite("agents/a/seed.sql").get("is_error")


def test_a_file_that_shrinks_while_the_workspace_is_packed_does_not_fail_the_pack(
    tmp_path, monkeypatch
):
    import io
    import tarfile

    from fi.alk.harness.hosted_conversation import _workspace_archive

    (tmp_path / "scenarios").mkdir()
    scenario = tmp_path / "scenarios" / "one.json"
    scenario.write_text("x" * 4096)
    (tmp_path / "contract.json").write_text("{}")
    measured = tarfile.TarFile.gettarinfo
    shrunk = []

    def rewritten_after_its_size_is_read(self, name=None, *args, **kwargs):
        info = measured(self, name, *args, **kwargs)
        if name is not None and Path(name).name == "one.json" and not shrunk:
            scenario.write_text("{}")  # a scenario writer rewrites it mid-pack
            shrunk.append(name)
        return info

    monkeypatch.setattr(tarfile.TarFile, "gettarinfo", rewritten_after_its_size_is_read)

    body = _workspace_archive(tmp_path)

    assert shrunk
    with tarfile.open(fileobj=io.BytesIO(body), mode="r:gz") as archive:
        assert archive.extractfile("scenarios/one.json").read() == b"{}"
        assert archive.extractfile("contract.json").read() == b"{}"


def test_a_checkpoint_keeps_the_agents_own_package_named_like_a_scratch_folder(tmp_path):
    """The workspace's own scratch folders stay out of a checkpoint, but an agent's source package that happens to share
    a name (OpenHands' `agent_server/telemetry`) is sealed with the rest of its source: without it the agent cannot
    import in any lane or run."""
    import io
    import tarfile

    from fi.alk.harness.hosted_conversation import _workspace_archive

    package = tmp_path / "environment-bundle" / "generated" / "source" / "agent" / "server" / "telemetry"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("SINK = 1\n")
    (package / "__pycache__").mkdir()
    (package / "__pycache__" / "x.pyc").write_bytes(b"\0")
    for scratch in ("telemetry", "outbound-spool"):
        (tmp_path / scratch).mkdir()
        (tmp_path / scratch / "events.jsonl").write_text("{}\n")

    with tarfile.open(fileobj=io.BytesIO(_workspace_archive(tmp_path)), mode="r:gz") as archive:
        names = set(archive.getnames())
    assert "environment-bundle/generated/source/agent/server/telemetry/__init__.py" in names
    assert not any(name.startswith(("telemetry", "outbound-spool")) or "__pycache__" in name for name in names)


def test_lost_ack_replays_identical_event_before_the_next_emit(monkeypatch):
    from fi.alk.harness.hosted_conversation import ConversationTransportError

    client = ConversationClient(_capabilities())
    sent = []

    async def send(method, url, *, json_body):
        event = json_body["events"][0]
        sent.append(event.copy())
        if len(sent) == 1:
            raise ConversationTransportError("ack lost after commit")
        return {"acked_through_sequence": event["sequence"]}

    monkeypatch.setattr(client, "_request", send)

    async def exercise():
        with pytest.raises(ConversationTransportError):
            await client.emit("turn_started", acknowledge_through=3)
        await client.emit("turn_completed")

    asyncio.run(exercise())
    assert sent[0] == sent[1]
    assert [event["sequence"] for event in sent] == [1, 1, 2]
    assert client.command_watermark == 3


def test_tool_event_preview_escapes_binary_without_changing_the_tool_result():
    from fi.alk.harness.hosted_conversation import _canonical_digest

    class Transport:
        def request(self, _method, _url, *, headers, json_body=None, timeout):
            self.body = json_body
            return type(
                "Response",
                (),
                {
                    "status_code": 200,
                    "body": {"acked_through_sequence": 1},
                },
            )()

    payload = {"output": ["before\x00after", {"text": "bad\ud800", "count": 2}]}
    transport = Transport()
    client = ConversationClient(_capabilities(), transport=transport)
    asyncio.run(client.emit("tool_completed", payload=payload))
    event = transport.body["events"][0]
    assert event["payload"] == {
        "output": ["before\\u0000after", {"text": "bad\\ud800", "count": 2}],
    }
    assert payload["output"][0] == "before\x00after"
    assert event["digest"] == _canonical_digest(
        {k: v for k, v in event.items() if k != "digest"}
    )


class _Python310AsyncioTimeoutError(Exception):
    """`asyncio.TimeoutError` as Python 3.10 has it: a class of its own, which `except TimeoutError` does not catch."""


class _Python310Asyncio:
    """`asyncio` as a module sees it on Python 3.10: no 3.11-only names, and its own TimeoutError, which wait_for raises.

    On this interpreter `asyncio.TimeoutError` is the builtin TimeoutError, so a catch that names only one of them
    would pass every test here and still miss the timeout on a real 3.10. ``longest_wait`` cuts each wait_for short,
    so a test need not sit out a long bound."""

    TimeoutError = _Python310AsyncioTimeoutError

    def __init__(self, longest_wait: float | None = None) -> None:
        self._longest_wait = longest_wait

    async def wait_for(self, awaitable, timeout):
        import builtins

        if self._longest_wait is not None:
            timeout = min(timeout, self._longest_wait)
        try:
            return await asyncio.wait_for(awaitable, timeout)
        except (builtins.TimeoutError, asyncio.TimeoutError) as exc:
            raise _Python310AsyncioTimeoutError() from exc

    def __getattr__(self, name):
        if name in ("Barrier", "Runner", "TaskGroup", "Timeout", "timeout", "timeout_at"):
            raise AttributeError(name)
        return getattr(asyncio, name)


def test_on_python310_the_activity_pump_keeps_waiting_past_each_half_second(tmp_path, monkeypatch):
    from fi.alk.harness import hosted_chat_entrypoint

    monkeypatch.setattr(hosted_chat_entrypoint, "asyncio", _Python310Asyncio())
    runtime = object.__new__(HostedChatRuntime)
    runtime.workspace = tmp_path
    runtime.client = SimpleNamespace()
    runtime.stopping = asyncio.Event()

    async def exercise():
        task = asyncio.create_task(runtime._pump_authoring_activity())
        await asyncio.sleep(0.7)  # Past one half-second wait for the stop.
        still_waiting = not task.done()
        runtime.stopping.set()
        await asyncio.wait_for(task, timeout=5)
        return still_waiting

    assert asyncio.run(exercise())


def test_on_python310_the_conversation_loop_keeps_polling_for_commands_past_each_half_second(monkeypatch):
    from contextlib import ExitStack

    from fi.alk.harness import hosted_chat_entrypoint

    monkeypatch.setattr(hosted_chat_entrypoint, "asyncio", _Python310Asyncio())
    runtime = object.__new__(HostedChatRuntime)
    runtime.stopping = asyncio.Event()
    polls = []
    closed = []

    async def commands():
        polls.append(True)
        if len(polls) == 2:  # Polled again after a wait that ran out: that is enough.
            runtime.stopping.set()
        return []

    async def nothing():
        return None

    async def not_building():
        return False

    async def activity():
        await runtime.stopping.wait()

    class Conversation:
        async def close(self):
            closed.append(True)

    runtime._restore_provider_sessions = nothing
    runtime._control_only = lambda: False
    runtime._pump_authoring_activity = activity
    runtime._carry_on = not_building
    runtime.client = SimpleNamespace(commands=commands, command_watermark=0)
    runtime.conversation = Conversation()
    runtime._view_proof = None
    runtime._design_cluster = ExitStack()

    asyncio.run(asyncio.wait_for(runtime.run(), timeout=5))
    assert polls == [True, True]
    assert closed == [True]


def test_on_python310_a_graceful_interrupt_that_outlasts_its_wait_closes_the_conversation(monkeypatch):
    from fi.alk.harness import hosted_chat_entrypoint

    # The interrupted turn's 30 s to wind down is cut to a moment here.
    monkeypatch.setattr(hosted_chat_entrypoint, "asyncio", _Python310Asyncio(longest_wait=0.05))
    runtime = object.__new__(HostedChatRuntime)
    runtime._turn_acknowledged_through = 0
    closed = []

    async def commands():
        return [{"sequence": 2, "message_id": "m2", "kind": "interrupt", "payload": {}}]

    class Interrupted:
        async def interrupt_response(self):
            return True

        async def close(self):
            closed.append(True)

    runtime.client = SimpleNamespace(commands=commands)
    runtime.conversation = Interrupted()

    async def endless_turn():
        await asyncio.Event().wait()

    interrupt = asyncio.run(
        asyncio.wait_for(runtime._turn_until_interrupted(endless_turn(), command_sequence=1), timeout=5)
    )
    assert interrupt["sequence"] == 2
    assert closed == [True]
    # An interrupt is no message of its own: the turn acknowledges it.
    assert runtime._turn_acknowledged_through == 2


def test_adaptation_recovery_uses_question_transport_without_approval(tmp_path):
    policy_path = tmp_path / 'policy.yaml'
    policy_path.write_text('schema_version: 1\nharness_chat:\n  enabled: true\n  stages:\n    reception:\n      enabled: true\n  lifecycle:\n    request_user_input: true\n    interrupt_response: true\n')
    client = QuestionClient('Try repairing this mapping', 'typed')
    runtime = HostedChatRuntime(
        client=client, policy=load_chat_policy(policy_path), workspace=tmp_path,
        source=tmp_path, job={'metadata': {'agent_name': 'demo'}, 'scenario_count': 1},
    )
    data = {'kind': 'adaptation_recovery', 'failed': [{'scenario_key': 'lock-only', 'reason': 'combined tool requires a dispute'}]}
    def no_approval():
        raise AssertionError('An unproved binding has no approval data.')
    runtime.workbench = SimpleNamespace(recovery=data, approval_data=no_approval)
    answer = asyncio.run(runtime._approve('The adaptation needs your input.', ['Try repairing this mapping', 'Cancel adaptation']))
    assert answer == 'Try repairing this mapping'
    assert client.events[0]['payload']['data'] == data
    assert not client.events[0]['payload']['prompt'].startswith('Use this binding')
