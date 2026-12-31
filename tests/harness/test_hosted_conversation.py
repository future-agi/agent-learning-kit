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


from fi.alk.harness.hosted_conversation import EVENT_SCHEMA_VERSION
from fi.alk.harness.hosted_conversation import ConversationTransportError
from fi.alk.harness.outbound import TransportError
from fi.alk.harness.outbound import TransportResponse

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
    # The checkpoint brought the session database back with the workspace. It is the cleaned
    # copy, so the cut-off invocation is not resumed from it: the message is answered again.
    (tmp_path / ".futureagi-adk.db").write_bytes(b"")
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
    assert resumed_conversation.resumed == []
    assert len(resumed_conversation.messages) == 1
    assert "third" in resumed_conversation.messages[0]
    assert "cut off" in resumed_conversation.messages[0]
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


@pytest.mark.parametrize("status", [400, 401, 403, 404, 409, 413, 422])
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


def test_idle_design_that_fails_to_seal_stops_instead_of_looping_finish_design(
    tmp_path, monkeypatch
):
    from fi.alk.harness.design.hosted import OUTPUT
    from fi.alk.harness.design.tools import FINISHED_MARKER, RESULT

    emitted: list[tuple[str, dict[str, Any]]] = []

    class FakeClient:
        command_watermark = 1
        turn_context: dict[str, Any] = {}

        async def emit(self, kind: str, **kwargs: Any):
            emitted.append((kind, kwargs))

        async def checkpoint(self, _workspace: Path):
            return {"digest": "sha256:" + "0" * 64, "size": 0}

    runtime = object.__new__(HostedChatRuntime)
    runtime.workspace = tmp_path
    runtime.job = {"metadata": {"design": {"name": "returns", "attempt_id": "att-1"}}}
    runtime.client = FakeClient()
    runtime.conversation = SimpleNamespace(stage_name="builder")
    runtime._asking = False
    runtime._last_progress = ("suite", 0)
    runtime._idle_turns = 3
    runtime._checkpoint_lock = asyncio.Lock()
    runtime._last_tool_checkpoint_at = None
    runtime._tool_checkpoint_debounce_seconds = 0.0
    runtime._endings = {}
    runtime._pending_endings = {}
    runtime._loose_ending_paths = set()
    runtime._control_only = lambda: False
    runtime._record_provider_session = lambda: False
    runtime._record_turn_spend = lambda: None
    runtime._consolidate_ending_shards = lambda: None

    calls = 0

    class FailingTools:
        reopen = False
        done = False

        async def finish_design(self, _args):
            nonlocal calls
            calls += 1
            return {
                "content": [
                    {
                        "text": "Not finished; nothing was sealed. design_check_files_invalid: drifted"
                    }
                ],
                "is_error": True,
            }

    runtime.design_tools = FailingTools()
    monkeypatch.setattr(
        "fi.alk.harness.design.workspace.load_design",
        lambda _workspace: SimpleNamespace(stage="suite"),
    )

    assert asyncio.run(runtime._carry_on_designing()) is False
    assert calls == 1
    assert runtime.design_tools.done is True
    result = json.loads((tmp_path / OUTPUT / RESULT).read_text(encoding="utf-8"))
    assert result["status"] == "failed"
    assert result["attempt_id"] == "att-1"
    assert result["failure"]["code"] == "design_stalled"
    assert (tmp_path / FINISHED_MARKER).is_file()
    assert any(
        kind == "assistant_message" and kw["payload"].get("error") == "design_stalled"
        for kind, kw in emitted
    )

    # Subsequent ticks must NOT re-invoke finish_design in an infinite loop.
    assert asyncio.run(runtime._carry_on_designing()) is False
    assert calls == 1


def test_design_http_402_spend_limit_stops_immediately_without_retrying(
    tmp_path, monkeypatch
):
    from fi.alk.harness.design.hosted import OUTPUT
    from fi.alk.harness.design.tools import FINISHED_MARKER, RESULT
    from fi.alk.harness.hosted_chat_entrypoint import _is_spend_limit_error

    assert _is_spend_limit_error(402, "anything") is True
    assert (
        _is_spend_limit_error(
            None,
            "the model call failed: API Error: 402 this run has used its model spend",
        )
        is True
    )
    assert _is_spend_limit_error(None, "the model call failed (402): limit") is True
    assert _is_spend_limit_error(402, "third-party billing 402", from_model_call=False) is False
    assert (
        _is_spend_limit_error(
            402, "this run has used its model spend", from_model_call=False
        )
        is True
    )
    assert _is_spend_limit_error(None, "order APP-BL-402 failed") is False
    assert _is_spend_limit_error(500, "internal server error") is False

    emitted: list[tuple[str, dict[str, Any]]] = []

    class FakeClient:
        command_watermark = 1
        turn_context: dict[str, Any] = {}

        async def emit(self, kind: str, **kwargs: Any):
            emitted.append((kind, kwargs))

    runtime = object.__new__(HostedChatRuntime)
    runtime.workspace = tmp_path
    runtime.job = {"metadata": {"design": {"name": "returns", "attempt_id": "att-402"}}}
    runtime.client = FakeClient()
    runtime.conversation = SimpleNamespace(stage_name="builder")
    runtime._asking = False
    runtime._failed_turns = 0
    runtime._partial_turns = 0
    runtime._retry_at = 0.0
    runtime._last_failure_error = ""
    runtime._last_progress = ("suite", 1)
    runtime._idle_turns = 0
    runtime._turn_acknowledged_through = 1
    runtime._end_turn = lambda message_id, outcome, **detail: {
        "command_message_id": message_id,
        "outcome": outcome,
        **detail,
    }
    runtime._journal_unsuccessful = lambda _j, _m: None

    async def noop_checkpoint():
        return {}

    runtime._checkpoint = noop_checkpoint

    class StubTools:
        reopen = False
        done = False

        async def finish_design(self, _args):
            raise AssertionError("finish_design must not run after HTTP 402 spend cap")

    runtime.design_tools = StubTools()
    asyncio.run(
        runtime._fail_turn(
            {},
            "m-1",
            "a-1",
            "inv-1",
            "I couldn't complete that turn: API Error: 402 this run has used its model spend",
            "spend_limit_exceeded",
        )
    )
    assert runtime.design_tools.done is True
    result = json.loads((tmp_path / OUTPUT / RESULT).read_text(encoding="utf-8"))
    assert result["status"] == "failed"
    assert result["attempt_id"] == "att-402"
    assert result["failure"]["code"] == "spend_limit_exceeded"
    assert (tmp_path / FINISHED_MARKER).is_file()
    assert asyncio.run(runtime._carry_on_designing()) is False


def test_design_repeated_failed_turns_respects_backoff_and_stops_at_limit(
    tmp_path, monkeypatch
):
    import time

    from fi.alk.harness.design.hosted import OUTPUT
    from fi.alk.harness.design.tools import RESULT
    from fi.alk.harness.hosted_chat_entrypoint import _FAILED_TURN_BACKOFF_SECONDS

    runtime = object.__new__(HostedChatRuntime)
    runtime.workspace = tmp_path
    runtime.job = {"metadata": {"design": {"name": "returns", "attempt_id": "att-fail"}}}
    runtime.client = SimpleNamespace(command_watermark=1)
    runtime._asking = False
    runtime._failed_turns = 1
    runtime._partial_turns = 0
    runtime._retry_at = time.monotonic() + 60.0
    runtime._last_failure_error = "stage_failed"
    runtime._last_progress = ("suite", 0)
    runtime._idle_turns = 0

    class StubTools:
        reopen = False
        done = False

        async def finish_design(self, _args):
            raise AssertionError("must not call finish_design during backoff or after limit")

    runtime.design_tools = StubTools()
    monkeypatch.setattr(
        "fi.alk.harness.design.workspace.load_design",
        lambda _workspace: SimpleNamespace(stage="suite"),
    )

    # During backoff window, do nothing and do not fail yet.
    assert asyncio.run(runtime._carry_on_designing()) is False
    assert not (tmp_path / OUTPUT / RESULT).exists()

    # Once failed turns exceed backoff budget, stop design cleanly.
    runtime._failed_turns = len(_FAILED_TURN_BACKOFF_SECONDS) + 1
    runtime._retry_at = 0.0
    assert asyncio.run(runtime._carry_on_designing()) is False
    assert runtime.design_tools.done is True
    result = json.loads((tmp_path / OUTPUT / RESULT).read_text(encoding="utf-8"))
    assert result["status"] == "failed"
    assert result["failure"]["code"] == "model_unavailable"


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
    policy_path = tmp_path / "policy.yaml"
    policy_path.write_text(
        "schema_version: 1\nharness_chat:\n  enabled: true\n  stages:\n    reception:\n      enabled: true\n  lifecycle:\n    request_user_input: true\n    interrupt_response: true\n"
    )
    client = QuestionClient("Try repairing this mapping", "typed")
    runtime = HostedChatRuntime(
        client=client,
        policy=load_chat_policy(policy_path),
        workspace=tmp_path,
        source=tmp_path,
        job={"metadata": {"agent_name": "demo"}, "scenario_count": 1},
    )
    data = {
        "kind": "adaptation_recovery",
        "failed": [
            {"scenario_key": "lock-only", "reason": "combined tool requires a dispute"}
        ],
    }

    def no_approval():
        raise AssertionError("An unproved binding has no approval data.")

    runtime.workbench = SimpleNamespace(recovery=data, approval_data=no_approval)
    answer = asyncio.run(
        runtime._approve(
            "The adaptation needs your input.",
            ["Try repairing this mapping", "Cancel adaptation"],
        )
    )
    assert answer == "Try repairing this mapping"
    assert client.events[0]["payload"]["data"] == data
    assert not client.events[0]["payload"]["prompt"].startswith("Use this binding")


def test_a_turn_cut_off_while_its_session_database_was_left_out_of_the_checkpoint_opens_fresh(
    tmp_path, monkeypatch
):
    """The platform still names the cut-off invocation, but the database holding it did not come
    back, so resuming it would fail the turn; the turn is answered again instead."""
    monkeypatch.setenv("ALK_HARNESS", "vertex-gemini")
    monkeypatch.setenv("ALK_GOOGLE_ADK_EXPLICITLY_APPROVED_BY_USER", "1")
    policy_path = tmp_path / "policy.yaml"
    policy_path.write_text(
        "schema_version: 1\nharness_chat:\n  enabled: true\n  stages:\n    reception:\n      enabled: true\n",
        encoding="utf-8",
    )
    (tmp_path / ".futureagi-conversation.json").write_text(
        json.dumps({"message-3": "started"})
    )

    class Client:
        def __init__(self):
            self.capabilities = _capabilities()
            self.turn_context = {
                **self.capabilities.turn_context,
                "active_invocation_id": "inv-3",
            }
            self.command_watermark = 0
            self.events = []

        async def emit(self, kind, **kwargs):
            self.events.append({"kind": kind, **kwargs})
            return self.events[-1]

        async def checkpoint(self, workspace):
            return {"digest": "sha256:" + "0" * 64, "size": 0}

        async def publish(self, digest, failed_scenarios=None):
            # The turn saves what it changed once it is answered; saving is not what this test is about.
            return {"applied": True}

        async def append_session(self, key, lines):
            return None

    class Conversation:
        stage = None
        stage_name = "run"

        def __init__(self):
            self.messages, self.resumed = [], []

        async def say(self, message, receive):
            self.messages.append(message)

        async def resume(self, invocation_id, receive):
            self.resumed.append(invocation_id)

        async def close(self):
            return None

    runtime = HostedChatRuntime(
        client=Client(),  # type: ignore[arg-type]
        policy=load_chat_policy(policy_path),
        workspace=tmp_path,
        source=tmp_path,
        job={"metadata": {"agent_name": "demo"}, "scenario_count": 1},
    )
    conversation = Conversation()
    runtime.conversation = conversation  # type: ignore[assignment]

    asyncio.run(
        runtime._handle(
            {
                "sequence": 3,
                "message_id": "message-3",
                "kind": "user_message",
                "payload": {"content": "third"},
            }
        )
    )

    assert conversation.resumed == []
    assert len(conversation.messages) == 1 and conversation.messages[0].endswith(
        "third"
    )


# -- The transcript mirror: what leaves the sandbox is cleaned, and a resumed session still works ---

import os  # noqa: E402
import subprocess  # noqa: E402

from transcript_fixtures import (  # noqa: E402
    PASSWORD,
    PLANTS,
    QUERY_KEY,
    SESSION_ID,
    StubAPI,
    UUIDS,
    build as build_transcript,
    api_thinking_blocks,
    pairing_problems,
    pointer_problems,
    thinking_blocks,
)

from fi.alk.harness.hosted_conversation import PlatformSessionStore  # noqa: E402


class StoringClient:
    """The platform's session store, in memory."""

    def __init__(self) -> None:
        self.posts: list[list[dict]] = []
        self.stored: list[dict] = []

    async def append_session(self, key, entries):
        self.posts.append(list(entries))
        self.stored.extend(entries)

    async def load_session(self, key):
        return {"entries": list(self.stored)}


def _mirror(raw: list[dict], *, split: int | None = None) -> list[dict]:
    """`raw` appended through one store, in one batch or two, and loaded back."""
    client = StoringClient()
    store = PlatformSessionStore(client)  # type: ignore[arg-type]
    cut = len(raw) if split is None else split
    for batch in (raw[:cut], raw[cut:]):
        asyncio.run(store.append({"project_key": "p", "session_id": SESSION_ID}, batch))
    return asyncio.run(store.load({"project_key": "p", "session_id": SESSION_ID})) or []


_CLI_VERSIONS = [(2, 1, 276), (2, 1, 318)]


@pytest.mark.parametrize(
    "cli_version", _CLI_VERSIONS, ids=lambda v: ".".join(map(str, v))
)
def test_a_mirrored_transcript_points_only_at_lines_it_holds(cli_version):
    raw = build_transcript("/work", cli_version)
    before = json.dumps(raw, sort_keys=True)

    for split in range(len(raw) + 1):
        loaded = _mirror(raw, split=split)

        assert pointer_problems(loaded) == [], f"split at {split}"
        assert thinking_blocks(loaded) == 0
        # Lines the CLI writes without a uuid for replay are not mirrored; a summary of a leaf is.
        assert not [
            one for one in loaded if str(one.get("type", "")).startswith("api-request")
        ]
        assert [one for one in loaded if one.get("type") == "summary"] == [
            {"type": "summary", "summary": "Ran two commands", "leafUuid": UUIDS["a6"]}
        ]
        # The three thinking-only lines are gone and every other line is kept, in order.
        assert [one["uuid"] for one in loaded if "uuid" in one] == [
            UUIDS[name] for name in ["u1", "a2", "u2", "a4", "u3", "b", "s1", "a6"]
        ]
    assert json.dumps(raw, sort_keys=True) == before, (
        "append changed the lines it was given"
    )


def test_a_mirrored_transcript_closes_each_gap_a_dropped_line_leaves():
    loaded = {
        one.get("uuid"): one for one in _mirror(build_transcript("/work"), split=6)
    }

    assert loaded[UUIDS["a2"]]["parentUuid"] == UUIDS["u1"]
    assert loaded[UUIDS["a4"]]["parentUuid"] == UUIDS["u2"]
    assert loaded[UUIDS["a6"]]["parentUuid"] == UUIDS["s1"]
    boundary = loaded[UUIDS["b"]]["compactMetadata"]
    # A dropped line comes out of the kept tail rather than being replaced by its parent, which
    # would pull a line from before the boundary into it.
    assert boundary["preservedMessages"]["uuids"] == [UUIDS["a4"], UUIDS["u3"]]
    assert boundary["preservedMessages"]["allUuids"] == [UUIDS["a4"], UUIDS["u3"]]
    assert boundary["preservedSegment"]["headUuid"] == UUIDS["a4"]
    assert boundary["preservedSegment"]["tailUuid"] == UUIDS["u3"]
    assert loaded[UUIDS["b"]]["logicalParentUuid"] == UUIDS["u3"]


def test_a_mirrored_transcript_keeps_counts_and_loses_credentials():
    loaded = {
        one.get("uuid"): one
        for one in _mirror(build_transcript("/work", (2, 1, 318)), split=6)
    }

    assert not [plant for plant in PLANTS if plant in json.dumps(list(loaded.values()))]
    result = loaded[UUIDS["u3"]]["toolUseResult"]
    assert result["totalTokens"] == 51234 and result["totalToolUseCount"] == 3
    assert result["usage"] == {"input_tokens": 12, "output_tokens": 900}
    assert result["db_password"] == "[redacted]"
    use = loaded[UUIDS["a4"]]["message"]["content"][0]
    assert use["input"]["password"] == "[redacted]"
    assert use["input"]["description"] == "second"
    assert use["id"] == "toolu_01T2" and use["name"] == "Bash"
    assert loaded[UUIDS["u3"]]["message"]["content"][0]["tool_use_id"] == "toolu_01T2"
    # Ids, hashes and request references are not text to clean.
    assert loaded[UUIDS["a4"]]["requestId"] == "req_011B"
    assert loaded[UUIDS["a4"]]["requestRef"] == "req_B"


def _nested(depth: int) -> dict:
    value: dict = {"leaf": "x"}
    for _ in range(depth):
        value = {"d": value}
    return value


def _nested_depth(value: Any) -> int | None:
    """How deep `_nested` built `value`, or None when it is not that shape any more."""
    depth = 0
    while isinstance(value, dict) and set(value) == {"d"}:
        value, depth = value["d"], depth + 1
    return depth if value == {"leaf": "x"} else None


# 400 is read whole by every supported Python (3.11 reads about 494 levels, 3.12 more); 5000 is past
# what any of them cleans, and 100,000 past what any of them can even copy.
@pytest.mark.parametrize("depth", [400, 5000, 100_000])
def test_a_deeply_nested_line_keeps_its_place_and_does_not_drop_the_batch(depth):
    raw = build_transcript("/work", (2, 1, 318))
    by_uuid = {one.get("uuid"): one for one in raw}
    by_uuid[UUIDS["a4"]]["message"]["content"][0]["input"] = _nested(depth)
    by_uuid[UUIDS["u3"]]["toolUseResult"] = _nested(depth)

    for split in (0, 6, len(raw)):
        loaded = _mirror(raw, split=split)

        # The batch is not dropped, and every pointer still resolves to a stored line.
        assert pointer_problems(loaded) == [], f"split at {split}"
        kept = {one.get("uuid"): one for one in loaded}
        assert UUIDS["a4"] in kept and UUIDS["u3"] in kept
        # Nested as deep as the cleaner can read it comes through cleaned; deeper is replaced.
        expected = _nested(depth) if depth < 1000 else "[redacted]"
        assert kept[UUIDS["a4"]]["message"]["content"][0]["input"] == expected
        assert kept[UUIDS["u3"]]["toolUseResult"] == expected
        assert kept[UUIDS["a4"]]["message"]["content"][0]["id"] == "toolu_01T2"
    # The caller's line is untouched (walked, not compared with ==, which is itself too deep).
    assert (
        _nested_depth(by_uuid[UUIDS["a4"]]["message"]["content"][0]["input"]) == depth
    )


def test_a_line_too_deep_to_copy_keeps_its_message_and_loses_only_the_deep_payload():
    """Too deep even for the copy (on every Python): the line keeps its message, its other blocks
    and its fields; only the payload that is too deep is replaced."""
    from fi.alk.harness.hosted_conversation import _copy_line

    raw = build_transcript("/work", (2, 1, 318))
    by_uuid = {one.get("uuid"): one for one in raw}
    use_line, result_line = by_uuid[UUIDS["a4"]], by_uuid[UUIDS["u3"]]
    before_use, before_result = (
        json.loads(json.dumps(use_line)),
        json.loads(json.dumps(result_line)),
    )
    use_line["message"]["content"][0]["input"] = _nested(100_000)
    result_line["toolUseResult"] = _nested(100_000)

    use = _copy_line(use_line)
    result = _copy_line(result_line)

    before_use["message"]["content"][0]["input"] = "[redacted]"
    assert use == before_use
    before_result["toolUseResult"] = "[redacted]"
    assert result == before_result


def test_a_line_too_deep_to_clean_elsewhere_still_cleans_the_text_it_keeps():
    """Deep in a field other than a tool's input or result: the line keeps its scalars, and a
    credential in one of them is cleaned as it would be on any other line."""
    from fi.alk.harness.hosted_conversation import _clean_entry_or_payload

    raw = build_transcript("/work", (2, 1, 318))
    line = json.loads(json.dumps({one.get("uuid"): one for one in raw}[UUIDS["u3"]]))
    line["message"]["content"] = [{"type": "tool_result", "content": _nested(5000)}]
    line["cwd"] = "https://bot:hunter2pass@api.example.com/work"

    cleaned = _clean_entry_or_payload(line)

    assert cleaned["uuid"] == UUIDS["u3"]
    assert cleaned["message"] == "[redacted]"
    assert "hunter2pass" not in cleaned["cwd"]
    assert cleaned["cwd"] == "https://api.example.com/work"


def test_a_batch_with_nothing_left_to_mirror_is_not_posted():
    only_replay = [
        {"type": "api-request", "id": "r", "sessionId": SESSION_ID},
        {
            "type": "api-request-blob",
            "sessionId": SESSION_ID,
            "hash": "h",
            "message": {"role": "assistant", "content": []},
        },
    ]
    client = StoringClient()
    store = PlatformSessionStore(client)  # type: ignore[arg-type]

    asyncio.run(
        store.append({"project_key": "p", "session_id": SESSION_ID}, only_replay)
    )

    assert client.posts == []


def test_an_empty_store_materializes_nothing_so_the_session_opens_fresh():
    from claude_agent_sdk import ClaudeAgentOptions
    from claude_agent_sdk._internal.session_resume import materialize_resume_session

    store = PlatformSessionStore(StoringClient())  # type: ignore[arg-type]
    options = ClaudeAgentOptions(cwd="/work", resume=SESSION_ID, session_store=store)

    # With no entries nothing is written, the CLI is handed a session it doesn't have and refuses
    # it, and the builder opens a fresh one (see
    # test_a_stored_session_the_provider_will_not_resume_opens_fresh in test_builder_chat.py).
    assert asyncio.run(store.load({"project_key": "p", "session_id": SESSION_ID})) == []
    assert asyncio.run(materialize_resume_session(options)) is None


def _resume_cli() -> tuple[str, tuple[int, int, int]]:
    """The CLI that reads the stored transcript, and its version."""
    import claude_agent_sdk

    required = os.environ.get("ALK_RESUME_CLI_REQUIRED") == "1"
    path = os.environ.get("ALK_RESUME_CLI_PATH") or str(
        Path(claude_agent_sdk.__file__).parent / "_bundled" / "claude"
    )

    def unavailable(reason: str):
        # CI sets ALK_RESUME_CLI_REQUIRED, so a missing CLI there is a failure, not a skip.
        (pytest.fail if required else pytest.skip)(reason)

    if not (Path(path).is_file() and os.access(path, os.X_OK)):
        unavailable(f"no CLI to resume with at {path}")
    try:
        said = subprocess.run(
            [path, "--version"], capture_output=True, text=True, timeout=60
        ).stdout
        version = tuple(int(part) for part in said.split()[0].split("."))
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        unavailable(f"{path} did not say its version")
    return path, version  # type: ignore[return-value]


def _resume_through_the_cli(cli: str, stub: StubAPI, store, cwd: Path, scratch: Path):
    """The SDK writes `store` out as it does on resume, and the CLI resumes it against the stub."""
    from claude_agent_sdk import ClaudeAgentOptions
    from claude_agent_sdk._internal.session_resume import materialize_resume_session

    home = scratch / "home"
    temp = scratch / "tmp"
    home.mkdir()
    temp.mkdir()
    options = ClaudeAgentOptions(
        cwd=str(cwd),
        resume=SESSION_ID,
        session_store=store,
        env={"CLAUDE_CONFIG_DIR": str(home / ".claude-source")},
    )
    materialized = asyncio.run(materialize_resume_session(options))
    assert materialized is not None
    env = {
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "HOME": str(home),
        "TMPDIR": str(temp),
        "CLAUDE_CONFIG_DIR": str(materialized.config_dir),
        "ANTHROPIC_BASE_URL": stub.url,
        "ANTHROPIC_API_KEY": "sk-ant-test-dummy",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        "DISABLE_TELEMETRY": "1",
        "DISABLE_ERROR_REPORTING": "1",
        "DISABLE_AUTOUPDATER": "1",
        # Anything that is not the stub has nowhere to go.
        "HTTP_PROXY": "http://127.0.0.1:9",
        "HTTPS_PROXY": "http://127.0.0.1:9",
        "NO_PROXY": "127.0.0.1,localhost",
    }
    try:
        done = subprocess.run(
            [
                cli,
                "-p",
                "RESUME_PROBE continue",
                "--resume",
                SESSION_ID,
                "--output-format",
                "stream-json",
                "--verbose",
                "--model",
                "claude-sonnet-4-5",
                "--max-turns",
                "1",
            ],
            cwd=str(cwd),
            env=env,
            capture_output=True,
            text=True,
            timeout=240,
            stdin=subprocess.DEVNULL,
        )
    finally:
        asyncio.run(materialized.cleanup())
    return done


def test_a_real_cli_resumes_the_cleaned_transcript_and_sends_it_whole(tmp_path):
    cli, version = _resume_cli()
    cwd = tmp_path / "work"
    cwd.mkdir()
    raw = build_transcript(str(cwd.resolve()), version)
    stub = StubAPI()
    try:
        cleaned_client = StoringClient()
        mirror = PlatformSessionStore(cleaned_client)  # type: ignore[arg-type]
        for batch in (raw[:6], raw[6:]):
            asyncio.run(
                mirror.append({"project_key": "p", "session_id": SESSION_ID}, batch)
            )
        raw_client = StoringClient()
        raw_client.stored = list(raw)

        class _RawReader(PlatformSessionStore):
            """Reads the stored lines as they are: load cleans, and the control must not."""

            async def load(self, key):
                return list((await self._client.load_session(dict(key)))["entries"])

        runs = {}
        for name, store in (
            ("raw", _RawReader(raw_client)),  # type: ignore[arg-type]
            ("cleaned", PlatformSessionStore(cleaned_client)),  # type: ignore[arg-type]
        ):
            scratch = tmp_path / name
            scratch.mkdir()
            done = _resume_through_the_cli(cli, stub, store, cwd.resolve(), scratch)
            runs[name] = (done, stub.probe_request("RESUME_PROBE"), list(stub.requests))
            stub.requests.clear()
    finally:
        stub.close()

    # The control: the same CLI, handed the raw store, does send what the cleaning removes, so
    # the checks below can fail.
    assert runs["raw"][1] is not None, runs["raw"][0].stderr[-800:]
    raw_body = runs["raw"][1]["body"]
    assert api_thinking_blocks(raw_body["messages"]) > 0
    # (The URL password sits in a line from before the compaction boundary, which the summary replaces.)
    assert all(plant in json.dumps(raw_body) for plant in (PASSWORD, QUERY_KEY))

    done, request, requests = runs["cleaned"]
    assert done.returncode == 0, done.stderr[-800:]
    results = [
        json.loads(one)
        for one in done.stdout.splitlines()
        if one.startswith("{") and '"type":"result"' in one.replace(" ", "")
    ]
    assert (
        results
        and not results[-1].get("is_error")
        and results[-1].get("result") == "STUB_OK"
    )
    assert request is not None
    messages = request["body"]["messages"]
    sent = json.dumps(request["body"])
    assert api_thinking_blocks(messages) == 0
    assert [plant for plant in PLANTS if plant in sent] == []
    assert pairing_problems(messages) == []
    # The whole cleaned history reached the API: the summary, the kept tail's tool round, the reply.
    assert "Summary: ran echo one." in sent
    assert "toolu_01T2" in sent and "[redacted]" in sent
    assert "Both commands ran." in sent


# -- The workspace checkpoint leaves out what is raw, and cleans what it must carry ------------------


def _members(archive: bytes) -> dict[str, bytes]:
    import io
    import tarfile

    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as tar:
        return {
            one.name: tar.extractfile(one).read()
            for one in tar.getmembers()
            if one.isfile()
        }


def test_the_checkpoint_leaves_out_the_cli_state_and_the_files_a_database_writes_mid_transaction(
    tmp_path,
):
    from fi.alk.harness.hosted_conversation import _workspace_archive

    for name in (
        ".claude/projects/p/s.jsonl",
        ".claude-coordinator/projects/p/s.jsonl",
        ".futureagi-adk.db-journal",
        ".futureagi-adk.db-wal",
        ".futureagi-adk.db-shm",
        "contract.json",
        "scenarios/one/scenario.json",
        "notes/.claude-notes.md",
    ):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("DB_PASSWORD=hunter2" if ".claude" in name else "{}")

    assert sorted(_members(_workspace_archive(tmp_path))) == [
        "contract.json",
        "notes/.claude-notes.md",
        "scenarios/one/scenario.json",
    ]


def test_the_checkpoint_carries_the_pending_question_cleaned_and_leaves_the_file_as_written(
    tmp_path,
):
    from fi.alk.harness.hosted_conversation import _workspace_archive

    pending = {
        "message_id": "m-1",
        "question": "Keep postgres://svc:Zq9fakePw41@db.internal/app?",
        "options": ["yes (DB_PASSWORD=hunter2)", "no"],
    }
    path = tmp_path / ".futureagi-pending-question.json"
    path.write_text(json.dumps(pending, sort_keys=True, separators=(",", ":")))
    written = path.read_bytes()

    packed = _members(_workspace_archive(tmp_path))[".futureagi-pending-question.json"]

    assert b"Zq9fakePw41" not in packed and b"hunter2" not in packed
    kept = json.loads(packed)
    assert kept["message_id"] == "m-1" and kept["options"][1] == "no"
    assert path.read_bytes() == written


_ADK_KEY = "sk-ant-api03-" + "A" * 90
_ADK_PLANTS = {
    "shapeless value under a credential name": b"hunter2",
    "url password": b"Zq9fakePw41",
    "key shape": _ADK_KEY.encode(),
    "named value in a summary": b"Blue-Sky-42",
    "password in a text part": b"Pw-In-Text-77",
    "a deleted row": b"DELETED-ROW-SECRET-xyz",
}


def _adk_database(path: Path) -> None:
    """A session database as ADK writes it: a tool call and result, a text part, a compaction
    summary, and a row that was deleted (its page is free, but still holds the text)."""
    import sqlite3

    from google.adk.events import Event
    from google.adk.events.event_actions import EventActions, EventCompaction
    from google.adk.sessions import DatabaseSessionService
    from google.genai import types

    async def write():
        service = DatabaseSessionService(
            db_url=f"sqlite+aiosqlite:///{path.as_posix()}"
        )
        session = await service.create_session(
            app_name="app", user_id="u", session_id="conv-builder"
        )
        call = types.Part(
            function_call=types.FunctionCall(
                name="query_db",
                args={
                    "dsn": "postgres://svc:Zq9fakePw41@db.internal/app",
                    "password": "hunter2",
                    "limit": 5,
                },
                id="c1",
            ),
            thought_signature=b"FAKESIGFAKESIG",
        )
        await service.append_event(
            session,
            Event(
                author="model",
                invocation_id="i1",
                content=types.Content(role="model", parts=[call]),
            ),
        )
        reply = types.Part(
            function_response=types.FunctionResponse(
                name="query_db",
                id="c1",
                response={
                    "result": {
                        "db_password": "hunter2",
                        "rows": ("row " * 300) + _ADK_KEY,
                    }
                },
            )
        )
        await service.append_event(
            session,
            Event(
                author="user",
                invocation_id="i1",
                content=types.Content(role="user", parts=[reply]),
            ),
        )
        await service.append_event(
            session,
            Event(
                author="model",
                invocation_id="i1",
                content=types.Content(
                    role="model",
                    parts=[
                        types.Part(
                            text="Connected to postgres://svc:Pw-In-Text-77@db.internal/app"
                        )
                    ],
                ),
            ),
        )
        compaction = EventActions(
            compaction=EventCompaction(
                start_timestamp=1.0,
                end_timestamp=2.0,
                compacted_content=types.Content(
                    role="model",
                    parts=[
                        types.Part(text="Summary: new_password: Blue-Sky-42 was set")
                    ],
                ),
            )
        )
        await service.append_event(
            session, Event(author="user", invocation_id="i2", actions=compaction)
        )
        await service.append_event(
            session,
            Event(
                author="model",
                invocation_id="i3",
                content=types.Content(
                    role="model", parts=[types.Part(text="DELETED-ROW-SECRET-xyz")]
                ),
            ),
        )
        if hasattr(service, "close"):
            await service.close()

    asyncio.run(write())
    with sqlite3.connect(path) as database:
        # Some SQLite builds (Debian and Ubuntu's) zero a deleted row's page by default; turn that
        # off so the freed page keeps the text everywhere, which is what the copy has to drop.
        database.execute("PRAGMA secure_delete = OFF")
        database.execute("DELETE FROM events WHERE invocation_id = 'i3'")


def test_the_checkpoint_carries_the_session_database_with_no_credential_in_any_byte_of_it(
    tmp_path,
):
    import gzip
    import sqlite3

    from google.adk.sessions import DatabaseSessionService

    from fi.alk.harness.hosted_conversation import _workspace_archive

    database = tmp_path / ".futureagi-adk.db"
    _adk_database(database)
    live = database.read_bytes()
    assert all(plant in live for plant in _ADK_PLANTS.values()), (
        "the plants are in the live file"
    )
    with sqlite3.connect(database) as one:
        keys = one.execute(
            "select id, app_name, user_id, session_id, invocation_id, timestamp from events order by rowid"
        ).fetchall()
        sessions = one.execute("select app_name, user_id, id from sessions").fetchall()

    before = sorted(tmp_path.rglob("*"))

    archive = _workspace_archive(tmp_path)

    # No copy of the database, raw or cleaned, is left in the workspace.
    assert sorted(tmp_path.rglob("*")) == before
    # Every byte of the archive, compressed or not, and every member of it.
    for what, plant in _ADK_PLANTS.items():
        assert plant not in gzip.decompress(archive), what
    assert database.read_bytes() == live, "the live database is untouched"
    members = _members(archive)
    assert sorted(members) == [".futureagi-adk.db"]
    packed = tmp_path / "packed" / ".futureagi-adk.db"
    packed.parent.mkdir()
    packed.write_bytes(members[".futureagi-adk.db"])
    with sqlite3.connect(packed) as one:
        assert (
            one.execute(
                "select id, app_name, user_id, session_id, invocation_id, timestamp from events order by rowid"
            ).fetchall()
            == keys
        )
        assert (
            one.execute("select app_name, user_id, id from sessions").fetchall()
            == sessions
        )

    async def reload():
        service = DatabaseSessionService(
            db_url=f"sqlite+aiosqlite:///{packed.as_posix()}"
        )
        return await service.get_session(
            app_name="app", user_id="u", session_id="conv-builder"
        )

    session = asyncio.run(reload())
    call = session.events[0].content.parts[0]
    assert (
        call.function_call.args["limit"] == 5
        and call.function_call.args["password"] == "[redacted]"
    )
    assert call.function_call.name == "query_db" and call.thought_signature is None
    answer = session.events[1].content.parts[0].function_response
    assert answer.response["result"]["db_password"] == "[redacted]"
    assert len(session.events) == 4
    assert (
        "Summary:"
        in session.events[3].actions.compaction.compacted_content.parts[0].text
    )


def test_a_session_database_that_cannot_be_cleaned_is_left_out_loudly(tmp_path, caplog):
    import sqlite3

    from fi.alk.harness.hosted_conversation import _workspace_archive

    database = tmp_path / ".futureagi-adk.db"
    _adk_database(database)
    with sqlite3.connect(database) as one:
        one.execute("UPDATE events SET event_data = 'not json' WHERE rowid = 1")
    (tmp_path / "contract.json").write_text("{}")

    with caplog.at_level("WARNING"):
        archive = _workspace_archive(tmp_path)

    assert sorted(_members(archive)) == ["contract.json"]
    assert any("session database" in one.getMessage() for one in caplog.records)


def test_a_session_database_with_a_table_the_cleaner_does_not_know_is_left_out_loudly(
    tmp_path, caplog
):
    import sqlite3

    from fi.alk.harness.hosted_conversation import _workspace_archive

    database = tmp_path / ".futureagi-adk.db"
    _adk_database(database)
    with sqlite3.connect(database) as one:
        one.execute("CREATE TABLE extra_cache (v TEXT)")
        one.execute(
            "INSERT INTO extra_cache VALUES ('token ghp_' || 'aB3dE5gH7jK9mN1pQ3sT5vX7zA9cE1gI3kM5')"
        )
    (tmp_path / "contract.json").write_text("{}")

    with caplog.at_level("WARNING"):
        archive = _workspace_archive(tmp_path)

    assert sorted(_members(archive)) == ["contract.json"]
    assert any("session database" in one.getMessage() for one in caplog.records)


def test_a_session_database_with_exactly_the_known_tables_is_still_carried(tmp_path):
    import sqlite3

    from fi.alk.harness.hosted_conversation import _workspace_archive

    database = tmp_path / ".futureagi-adk.db"
    _adk_database(database)
    with sqlite3.connect(database) as one:
        tables = {
            row[0]
            for row in one.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
    assert tables == {
        "adk_internal_metadata",
        "app_states",
        "events",
        "sessions",
        "user_states",
    }

    assert ".futureagi-adk.db" in _members(_workspace_archive(tmp_path))


def test_the_checkpoint_leaves_out_the_temporary_sibling_of_a_file_it_cleans(tmp_path):
    from fi.alk.harness.hosted_conversation import _workspace_archive

    for name in (
        ".futureagi-pending-question.tmp",
        ".futureagi-adk.tmp",
        ".futureagi-adk.db.tmp",
    ):
        (tmp_path / name).write_text("DB_PASSWORD=hunter2")
    (tmp_path / "scenarios").mkdir()
    (tmp_path / "scenarios" / "keep.tmp").write_text("{}")
    (tmp_path / "contract.json").write_text("{}")

    members = _members(_workspace_archive(tmp_path))

    assert b"hunter2" not in b"".join(members.values())
    assert sorted(members) == ["contract.json", "scenarios/keep.tmp"]


def test_the_checkpoint_cleans_the_state_the_session_database_keeps(tmp_path):
    import gzip
    import sqlite3

    from google.adk.events import Event
    from google.adk.events.event_actions import EventActions
    from google.adk.sessions import DatabaseSessionService
    from google.genai import types

    from fi.alk.harness.hosted_conversation import _workspace_archive

    database = tmp_path / ".futureagi-adk.db"

    async def write():
        service = DatabaseSessionService(
            db_url=f"sqlite+aiosqlite:///{database.as_posix()}"
        )
        session = await service.create_session(
            app_name="app", user_id="u", session_id="conv-builder"
        )
        delta = EventActions(
            state_delta={
                "db": "postgres://svc:StateDeltaPw91@db.internal/app",
                "turns": 3,
            }
        )
        await service.append_event(
            session,
            Event(
                author="model",
                invocation_id="i1",
                actions=delta,
                content=types.Content(role="model", parts=[types.Part(text="ok")]),
            ),
        )
        if hasattr(service, "close"):
            await service.close()

    asyncio.run(write())
    with sqlite3.connect(database) as one:
        one.execute(
            "INSERT OR REPLACE INTO app_states (app_name, state, update_time) VALUES ('app', ?, 0)",
            (json.dumps({"k": "DB_PASSWORD=AppStatePw55"}),),
        )
        one.execute(
            "INSERT OR REPLACE INTO user_states (app_name, user_id, state, update_time) VALUES ('app', 'u', ?, 0)",
            (json.dumps({"k": "DB_PASSWORD=UserStatePw66"}),),
        )
        one.execute(
            "UPDATE sessions SET state = ? ",
            (
                json.dumps(
                    {
                        "db": "postgres://svc:StateDeltaPw91@db.internal/app",
                        "own": "DB_PASSWORD=SessionStatePw77",
                        "turns": 3,
                    }
                ),
            ),
        )
        keys = (
            one.execute("select app_name, user_id, id from sessions").fetchall(),
            one.execute("select app_name from app_states").fetchall(),
            one.execute("select app_name, user_id from user_states").fetchall(),
        )
    plants = [b"StateDeltaPw91", b"AppStatePw55", b"UserStatePw66", b"SessionStatePw77"]
    assert all(plant in database.read_bytes() for plant in plants)

    archive = _workspace_archive(tmp_path)

    for plant in plants:
        assert plant not in gzip.decompress(archive), plant
    packed = tmp_path / "packed.db"
    packed.write_bytes(_members(archive)[".futureagi-adk.db"])
    with sqlite3.connect(packed) as one:
        assert (
            one.execute("select app_name, user_id, id from sessions").fetchall(),
            one.execute("select app_name from app_states").fetchall(),
            one.execute("select app_name, user_id from user_states").fetchall(),
        ) == keys

    async def reload():
        service = DatabaseSessionService(
            db_url=f"sqlite+aiosqlite:///{packed.as_posix()}"
        )
        return await service.get_session(
            app_name="app", user_id="u", session_id="conv-builder"
        )

    session = asyncio.run(reload())
    assert session.state["turns"] == 3 and "StateDeltaPw91" not in json.dumps(
        session.state
    )


def test_the_checkpoint_key_masks_the_state_the_session_database_keeps(tmp_path):
    import gzip
    import sqlite3

    from google.adk.events import Event
    from google.adk.events.event_actions import EventActions
    from google.adk.sessions import DatabaseSessionService
    from google.genai import types

    from fi.alk.harness.hosted_conversation import _workspace_archive

    database = tmp_path / ".futureagi-adk.db"

    async def write():
        service = DatabaseSessionService(
            db_url=f"sqlite+aiosqlite:///{database.as_posix()}"
        )
        session = await service.create_session(
            app_name="app", user_id="u", session_id="conv-builder"
        )
        delta = EventActions(
            state_delta={"api_key": "shapelessDeltaOne", "city": "Paris", "turns": 3}
        )
        await service.append_event(
            session,
            Event(
                author="model",
                invocation_id="i1",
                actions=delta,
                content=types.Content(role="model", parts=[types.Part(text="ok")]),
            ),
        )
        if hasattr(service, "close"):
            await service.close()

    asyncio.run(write())
    with sqlite3.connect(database) as one:
        one.execute(
            "INSERT OR REPLACE INTO app_states (app_name, state, update_time) VALUES ('app', ?, 0)",
            (json.dumps({"api_key": "shapelessAppTwo", "city": "Paris"}),),
        )
        one.execute(
            "INSERT OR REPLACE INTO user_states (app_name, user_id, state, update_time) VALUES ('app', 'u', ?, 0)",
            (json.dumps({"api_key": "shapelessUserThree", "city": "Paris"}),),
        )
        one.execute(
            "UPDATE sessions SET state = ? ",
            (
                json.dumps(
                    {"api_key": "shapelessSessionFour", "city": "Paris", "turns": 3}
                ),
            ),
        )
    plants = [
        b"shapelessDeltaOne",
        b"shapelessAppTwo",
        b"shapelessUserThree",
        b"shapelessSessionFour",
    ]
    assert all(plant in database.read_bytes() for plant in plants)

    archive = _workspace_archive(tmp_path)

    for plant in plants:
        assert plant not in gzip.decompress(archive), plant
    packed = tmp_path / "packed.db"
    packed.write_bytes(_members(archive)[".futureagi-adk.db"])
    with sqlite3.connect(packed) as one:
        states = [
            json.loads(row[0])
            for table in ("sessions", "app_states", "user_states")
            for row in one.execute(f"select state from {table}")
        ]
        event = json.loads(one.execute("select event_data from events").fetchone()[0])
    assert states and all(state["api_key"] == "[redacted]" for state in states)
    assert all(state["city"] == "Paris" for state in states)
    assert [state["turns"] for state in states if "turns" in state] == [3]
    delta = event["actions"].get("state_delta") or event["actions"].get("stateDelta")
    assert delta == {"api_key": "[redacted]", "city": "Paris", "turns": 3}


def test_a_line_stored_raw_before_the_mirror_cleaned_comes_back_cleaned_on_load():
    raw = build_transcript("/work", (2, 1, 318))
    client = StoringClient()
    client.stored.extend(json.loads(json.dumps(raw)))
    assert any(plant in json.dumps(client.stored) for plant in PLANTS)
    assert thinking_blocks(client.stored) > 0
    store = PlatformSessionStore(client)  # type: ignore[arg-type]

    loaded = (
        asyncio.run(store.load({"project_key": "p", "session_id": SESSION_ID})) or []
    )

    assert not [plant for plant in PLANTS if plant in json.dumps(loaded)]
    assert thinking_blocks(loaded) == 0
    assert pointer_problems(loaded) == []
    assert [one["uuid"] for one in loaded if "uuid" in one] == [
        UUIDS[name] for name in ["u1", "a2", "u2", "a4", "u3", "b", "s1", "a6"]
    ]
    # The stored lines are left as they were, and a line already cleaned comes back as it is.
    assert any(plant in json.dumps(client.stored) for plant in PLANTS)
    second = StoringClient()
    second.stored.extend(loaded)
    again = asyncio.run(
        PlatformSessionStore(second).load(
            {"project_key": "p", "session_id": SESSION_ID}
        )  # type: ignore[arg-type]
    )
    assert again == loaded


def test_a_workspace_holding_the_actor_list_and_the_simulator_prompt_packs_no_credential(
    tmp_path,
):
    from types import SimpleNamespace

    from fi.alk.harness.hosted_conversation import _workspace_archive
    from fi.alk.harness.world.tools import world_actor_tools, world_tools
    from fi.alk.harness.contract import AgentContract

    key = "AKIA" + "IOSFODNN7EXAMPLE"
    add, _drop, _note = world_actor_tools(
        tmp_path, SimpleNamespace(modality="chat", model_dump=lambda: {})
    )
    contract = AgentContract(
        agent="support", modality="chat", tools=[{"name": "lookup"}]
    )
    server, _world = world_tools(contract, tmp_path)
    write = {one.name: one.handler for one in server.tools}["write_simulator_prompt"]
    body = "You are a caller with persona {{ persona }}. Follow {{ instruction }} and ask natural follow-up questions."

    # What the builder sends first holds the key; each writer refuses it, then takes the placeholder.
    assert asyncio.run(
        add.handler(
            {
                "id": "it_desk",
                "name": "IT desk",
                "role": "Teammate",
                "prompt": f"You hold the shared key {key}",
                "identities": {"aws": key},
            }
        )
    ).get("is_error")
    assert asyncio.run(write({"prompt": f"{body} The caller reads out {key}"})).get(
        "is_error"
    )
    assert not asyncio.run(
        add.handler(
            {
                "id": "it_desk",
                "name": "IT desk",
                "role": "Teammate",
                "prompt": "You hold the shared key $AWS_KEY_ID",
            }
        )
    ).get("is_error")
    assert not asyncio.run(
        write({"prompt": body + " The caller reads out $AWS_KEY_ID"})
    ).get("is_error")

    members = _members(_workspace_archive(tmp_path))
    assert "actors.json" in members and "simulator_prompt.md" in members
    assert not [name for name, content in members.items() if key.encode() in content]


def test_an_unexpected_failure_cleaning_the_session_database_is_logged_with_its_traceback(
    tmp_path, caplog, monkeypatch
):
    from fi.alk.harness import hosted_conversation
    from fi.alk.harness.hosted_conversation import _workspace_archive

    _adk_database(tmp_path / ".futureagi-adk.db")
    (tmp_path / "contract.json").write_text("{}")

    def new_shape(*_args, **_kwargs):
        raise TypeError("an event shape the cleaner does not know")

    monkeypatch.setattr(hosted_conversation, "_clean_adk_event", new_shape)
    with caplog.at_level("WARNING"):
        archive = _workspace_archive(tmp_path)

    # Left out, so nothing raw leaves, and loud enough that a bug here is not mistaken for a damaged file.
    assert sorted(_members(archive)) == ["contract.json"]
    unexpected = [
        one for one in caplog.records if "session database" in one.getMessage()
    ]
    assert len(unexpected) == 1
    assert unexpected[0].levelname == "ERROR"
    assert unexpected[0].exc_info and unexpected[0].exc_info[0] is TypeError


def test_a_damaged_session_database_is_a_warning_with_its_traceback(tmp_path, caplog):
    import sqlite3

    from fi.alk.harness.hosted_conversation import _workspace_archive

    database = tmp_path / ".futureagi-adk.db"
    _adk_database(database)
    with sqlite3.connect(database) as one:
        one.execute("UPDATE events SET event_data = 'not json' WHERE rowid = 1")

    with caplog.at_level("WARNING"):
        _workspace_archive(tmp_path)

    expected = [one for one in caplog.records if "session database" in one.getMessage()]
    assert len(expected) == 1 and expected[0].levelname == "WARNING"
    assert expected[0].exc_info and issubclass(expected[0].exc_info[0], ValueError)


def test_a_workspace_written_by_an_older_kit_packs_without_the_actor_file_or_prompt_that_hold_a_key(
    tmp_path, caplog
):
    from fi.alk.harness.hosted_conversation import _workspace_archive

    key = "AKIA" + "IOSFODNN7EXAMPLE"
    (tmp_path / "actors.json").write_text(
        json.dumps({"actors": [{"id": "it_desk", "prompt": f"You hold {key}"}]})
    )
    (tmp_path / "simulator_prompt.md").write_text(f"The caller reads out {key}")
    (tmp_path / "contract.json").write_text("{}")

    with caplog.at_level("WARNING"):
        members = _members(_workspace_archive(tmp_path))

    assert sorted(members) == ["contract.json"]
    assert not [name for name, content in members.items() if key.encode() in content]
    said = [one.getMessage() for one in caplog.records if one.levelname == "WARNING"]
    assert any("actors.json" in one for one in said) and any(
        "simulator_prompt.md" in one for one in said
    )
    assert not any(key in one for one in said)


def test_an_honest_actor_file_and_simulator_prompt_pack_unchanged(tmp_path):
    from fi.alk.harness.hosted_conversation import _workspace_archive

    actors = json.dumps(
        {"actors": [{"id": "it_desk", "prompt": "You hold the shared key $AWS_KEY_ID"}]}
    )
    prompt = "You are a caller with persona {{ persona }}. Follow {{ instruction }}."
    (tmp_path / "actors.json").write_text(actors)
    (tmp_path / "simulator_prompt.md").write_text(prompt)

    members = _members(_workspace_archive(tmp_path))

    assert (
        members["actors.json"] == actors.encode()
        and members["simulator_prompt.md"] == prompt.encode()
    )


def test_the_checkpoint_copy_answers_a_tool_call_the_restart_cut_off(tmp_path):
    """A resumed turn sends the stored history, and a call with no response is refused by the
    model. The copy closes it; the live database is left as it is."""
    from google.adk.events import Event
    from google.adk.sessions import DatabaseSessionService
    from google.genai import types

    from fi.alk.harness.hosted_conversation import _workspace_archive

    def service(path):
        return DatabaseSessionService(db_url=f"sqlite+aiosqlite:///{path.as_posix()}")

    database = tmp_path / ".futureagi-adk.db"

    async def write():
        live = service(database)
        session = await live.create_session(
            app_name="app", user_id="u", session_id="conv-builder"
        )
        call = types.FunctionCall(name="submit_scenario", args={"name": "a"}, id="c9")
        await live.append_event(
            session,
            Event(
                author="model",
                invocation_id="i1",
                content=types.Content(
                    role="model", parts=[types.Part(function_call=call)]
                ),
            ),
        )
        if hasattr(live, "close"):
            await live.close()

    async def read(path):
        opened = service(path)
        session = await opened.get_session(
            app_name="app", user_id="u", session_id="conv-builder"
        )
        if hasattr(opened, "close"):
            await opened.close()
        return [
            part.function_response
            for event in session.events
            for part in (event.content.parts if event.content else [])
            if part.function_response
        ]

    asyncio.run(write())
    restored = tmp_path / "restored.db"
    restored.write_bytes(_members(_workspace_archive(tmp_path))[".futureagi-adk.db"])

    (answer,) = asyncio.run(read(restored))
    assert answer.id == "c9" and answer.name == "submit_scenario"
    assert "cut off" in answer.response["error"]
    assert asyncio.run(read(database)) == []


@pytest.mark.parametrize("gap", [0.5, 0.0004])
def test_each_cut_off_call_is_answered_beside_its_own_call(tmp_path, gap):
    """Two calls made in separate events can both be open at a restart. Each gets its own
    response, right after its call, so the model's next request pairs them."""
    from google.adk.events import Event
    from google.adk.flows.llm_flows.contents import _get_contents
    from google.adk.sessions import DatabaseSessionService
    from google.genai import types

    from fi.alk.harness.hosted_conversation import _workspace_archive

    def service(path):
        return DatabaseSessionService(db_url=f"sqlite+aiosqlite:///{path.as_posix()}")

    database = tmp_path / ".futureagi-adk.db"
    asked = 1_700_000_000.0

    def called(call_id, invocation, at, branch=None):
        call = types.FunctionCall(name=f"tool_{call_id}", args={}, id=call_id)
        return Event(
            author="model",
            invocation_id=invocation,
            branch=branch,
            timestamp=at,
            content=types.Content(role="model", parts=[types.Part(function_call=call)]),
        )

    async def write():
        live = service(database)
        session = await live.create_session(
            app_name="app", user_id="u", session_id="conv-builder"
        )
        await live.append_event(session, called("c1", "i1", asked))
        await live.append_event(
            session, called("c2", "i2", asked + gap, branch="root.worker")
        )
        if hasattr(live, "close"):
            await live.close()

    async def read(path):
        opened = service(path)
        session = await opened.get_session(
            app_name="app", user_id="u", session_id="conv-builder"
        )
        if hasattr(opened, "close"):
            await opened.close()
        return session.events

    asyncio.run(write())
    restored = tmp_path / "restored.db"
    restored.write_bytes(_members(_workspace_archive(tmp_path))[".futureagi-adk.db"])
    events = asyncio.run(read(restored))

    assert [
        (
            [call.id for call in event.get_function_calls()],
            [answer.id for answer in event.get_function_responses()],
            event.invocation_id,
            event.branch,
        )
        for event in events
    ] == [
        (["c1"], [], "i1", None),
        ([], ["c1"], "i1", None),
        (["c2"], [], "i2", "root.worker"),
        ([], ["c2"], "i2", "root.worker"),
    ]
    following = Event(
        author="user",
        invocation_id="i3",
        content=types.Content(role="user", parts=[types.Part(text="go on")]),
    )
    sent = [
        [
            (part.function_call or part.function_response).id
            for part in content.parts
            if part.function_call or part.function_response
        ]
        for content in _get_contents(None, [*events, following], "model")
    ]
    assert [ids for ids in sent if ids] == [["c1"], ["c1"], ["c2"], ["c2"]]


def test_workspace_pack_excludes_transient_and_tooling_directories(tmp_path):
    """_pack prunes .claude, .git, .venv, venv, node_modules, __pycache__,
    .pytest_cache, .mypy_cache and symlinked directories at any depth."""
    import io
    import tarfile

    from fi.alk.harness.hosted_conversation import _pack

    (tmp_path / "contract.json").write_text("{}", encoding="utf-8")
    (tmp_path / "scenarios").mkdir()
    (tmp_path / "scenarios" / "s1.json").write_text("{}", encoding="utf-8")
    for excluded in (
        ".claude",
        ".claude-coordinator",
        ".git",
        ".venv",
        "venv",
        "node_modules",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        "nested/.git",
        "nested/node_modules",
        "nested/.venv",
        "nested/.pytest_cache",
        "nested/.mypy_cache",
    ):
        folder = tmp_path / excluded
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "noise.txt").write_text("skip-me", encoding="utf-8")

    external = tmp_path.parent / "external_target"
    external.mkdir(exist_ok=True)
    (external / "outside.txt").write_text("secret", encoding="utf-8")
    (tmp_path / "linked_dir").symlink_to(external)

    raw = _pack(tmp_path)
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as archive:
        names = set(archive.getnames())

    assert "contract.json" in names
    assert "scenarios/s1.json" in names
    assert not any("noise.txt" in name for name in names)
    assert not any("linked_dir" in name or "outside.txt" in name for name in names)


def test_workspace_pack_enforces_archive_size_cap(tmp_path, monkeypatch):
    """_pack_to_file raises WorkspaceArchiveTooLarge once compressed output exceeds the cap."""
    from fi.alk.harness import hosted_conversation
    from fi.alk.harness.hosted_conversation import WorkspaceArchiveTooLarge, _pack_to_file

    (tmp_path / "blob.bin").write_bytes(os.urandom(8192))
    monkeypatch.setattr(hosted_conversation, "_MAX_CHECKPOINT_ARCHIVE_BYTES", 512)
    with pytest.raises(WorkspaceArchiveTooLarge):
        _pack_to_file(tmp_path)


class _StrictHttp11Server:
    """Minimal RFC 9112 HTTP/1.1 capture server over a real loopback TCP socket."""

    def __init__(self) -> None:
        import socket
        import threading
        import time
        from collections import deque

        self._socket = socket
        self._threading = threading
        self._time = time
        self.requests: list[dict[str, Any]] = []
        self.responses: deque[tuple[int, dict[str, str], bytes]] = deque()
        self._sock: socket.socket | None = None
        self._port = 0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def url(self, path: str) -> str:
        return f"http://127.0.0.1:{self._port}{path}"

    def __enter__(self):
        self._sock = self._socket.create_server(("127.0.0.1", 0))
        self._sock.settimeout(0.5)
        self._port = int(self._sock.getsockname()[1])
        self._thread = self._threading.Thread(target=self._serve, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._stop.set()
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
        if self._thread is not None:
            self._thread.join(timeout=5.0)
            assert not self._thread.is_alive()

    def _serve(self) -> None:
        assert self._sock is not None
        while not self._stop.is_set():
            try:
                conn, _addr = self._sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            with conn:
                conn.settimeout(5.0)
                self._handle(conn)

    @staticmethod
    def _recv_until(conn: Any, buf: bytearray, marker: bytes) -> bytes | None:
        while True:
            idx = buf.find(marker)
            if idx != -1:
                out = bytes(buf[:idx])
                del buf[: idx + len(marker)]
                return out
            try:
                chunk = conn.recv(65536)
            except TimeoutError:
                return None
            if not chunk:
                return None
            buf.extend(chunk)

    @staticmethod
    def _recv_exact(conn: Any, buf: bytearray, count: int) -> tuple[bytes, bool]:
        while len(buf) < count:
            try:
                chunk = conn.recv(65536)
            except TimeoutError:
                data = bytes(buf)
                buf.clear()
                return data, False
            if not chunk:
                data = bytes(buf)
                buf.clear()
                return data, False
            buf.extend(chunk)
        data = bytes(buf[:count])
        del buf[:count]
        return data, True

    def _handle(self, conn: Any) -> None:
        buf = bytearray()
        raw_head = self._recv_until(conn, buf, b"\r\n\r\n")
        if raw_head is None:
            self.requests.append(
                {
                    "request_line": "",
                    "raw_head": bytes(buf),
                    "headers": [],
                    "body": b"",
                    "violations": ["incomplete request head"],
                }
            )
            self._send(
                conn,
                400,
                {"Content-Type": "application/json"},
                b'{"error": "bad head"}',
            )
            return

        lines = raw_head.decode("latin-1").split("\r\n")
        request_line = lines[0]
        headers: list[tuple[str, str]] = []
        violations: list[str] = []
        for line in lines[1:]:
            if ":" not in line:
                violations.append(f"malformed header: {line!r}")
                continue
            name, value = line.split(":", 1)
            headers.append((name.strip().lower(), value.strip()))

        cl_values = [v for k, v in headers if k == "content-length"]
        te_values = [v for k, v in headers if k == "transfer-encoding"]
        if cl_values and te_values:
            violations.append("both content-length and transfer-encoding")
        if len(cl_values) > 1:
            violations.append("duplicate content-length")
        for cl in cl_values:
            if not cl.isdigit():
                violations.append(f"invalid content-length: {cl!r}")
        for te in te_values:
            if te.lower() != "chunked":
                violations.append(f"unsupported transfer-encoding: {te!r}")

        body = b""
        if not violations:
            if te_values and all(te.lower() == "chunked" for te in te_values):
                parts: list[bytes] = []
                while True:
                    size_line = self._recv_until(conn, buf, b"\r\n")
                    if size_line is None:
                        violations.append("truncated chunk size line")
                        break
                    size_token = size_line.split(b";", 1)[0].strip()
                    if not size_token or any(
                        c not in b"0123456789abcdefABCDEF" for c in size_token
                    ):
                        violations.append(f"invalid chunk size: {size_line!r}")
                        break
                    chunk_size = int(size_token, 16)
                    if chunk_size == 0:
                        trailer = self._recv_until(conn, buf, b"\r\n")
                        if trailer != b"":
                            violations.append(
                                f"malformed chunk terminator: {trailer!r}"
                            )
                        break
                    data, ok = self._recv_exact(conn, buf, chunk_size + 2)
                    if not ok or len(data) < chunk_size + 2:
                        violations.append("short chunked body")
                        parts.append(data[:chunk_size])
                        break
                    if data[-2:] != b"\r\n":
                        violations.append("missing chunk CRLF")
                        parts.append(data[:chunk_size])
                        break
                    parts.append(data[:chunk_size])
                body = b"".join(parts)
            elif len(cl_values) == 1 and cl_values[0].isdigit():
                expected = int(cl_values[0])
                data, ok = self._recv_exact(conn, buf, expected)
                if not ok:
                    violations.append(
                        f"short body: expected {expected}, got {len(data)}"
                    )
                body = data

        self.requests.append(
            {
                "request_line": request_line,
                "raw_head": raw_head,
                "headers": headers,
                "body": body,
                "violations": violations,
            }
        )
        if violations:
            status, resp_headers, resp_body = (
                400,
                {"Content-Type": "application/json"},
                b'{"error": "rfc9112 framing violation"}',
            )
        elif self.responses:
            status, resp_headers, resp_body = self.responses.popleft()
        else:
            status, resp_headers, resp_body = (
                200,
                {"Content-Type": "application/json"},
                b'{"stored": true}',
            )
        self._send(conn, status, resp_headers, resp_body)

    def _send(
        self, conn: Any, status: int, headers: dict[str, str], body: bytes
    ) -> None:
        reason = {200: "OK", 400: "Bad Request", 503: "Service Unavailable"}.get(
            status, "Status"
        )
        head = [
            f"HTTP/1.1 {status} {reason}",
            f"Content-Length: {len(body)}",
            "Connection: close",
            *(f"{k}: {v}" for k, v in headers.items()),
            "",
            "",
        ]
        try:
            conn.sendall("\r\n".join(head).encode("latin-1") + body)
            conn.shutdown(self._socket.SHUT_WR)
            deadline = self._time.monotonic() + 0.5
            while True:
                remaining = deadline - self._time.monotonic()
                if remaining <= 0:
                    break
                conn.settimeout(remaining)
                if not conn.recv(65536):
                    break
        except OSError:
            pass


@pytest.mark.parametrize(
    "mode",
    ["in-memory", "rolled-to-disk", "bytes-path"],
)
def test_checkpoint_frames_one_fixed_length_body_on_the_socket(
    tmp_path, monkeypatch, mode
):
    """Real loopback TCP socket RFC 9112 wire-framing gate: every checkpoint PUT
    (in-memory spool, rolled-to-disk spool, and bytes-path) sends exactly one
    Content-Length, zero Transfer-Encoding, exact body length + digest, and
    rewinds cleanly across a 503 -> 200 retry."""
    import gzip
    import hashlib
    import io
    import tarfile
    import tempfile

    import requests

    from fi.alk.harness import hosted_conversation
    from fi.alk.harness.outbound import RequestsTransport

    (tmp_path / "contract.json").write_text(
        '{"ok": true, "pad": "' + ("x" * 256) + '"}', encoding="utf-8"
    )
    if mode == "rolled-to-disk":
        monkeypatch.setattr(hosted_conversation, "_CHECKPOINT_SPOOL_BYTES", 32)
    elif mode == "bytes-path":
        monkeypatch.setattr(
            hosted_conversation,
            "_workspace_archive",
            lambda ws: hosted_conversation._default_workspace_archive(ws),
        )
    monkeypatch.setattr(hosted_conversation, "_INITIAL_BACKOFF_SECONDS", 0.0)
    monkeypatch.setattr(hosted_conversation, "_MAX_BACKOFF_SECONDS", 0.0)

    rollover_calls = 0
    orig_rollover = tempfile.SpooledTemporaryFile.rollover

    def _spy_rollover(self_file):
        nonlocal rollover_calls
        rollover_calls += 1
        return orig_rollover(self_file)

    monkeypatch.setattr(tempfile.SpooledTemporaryFile, "rollover", _spy_rollover)

    seen_payloads: list[object] = []
    with _StrictHttp11Server() as server:
        server.responses.append(
            (
                503,
                {"Content-Type": "application/json", "Retry-After": "0"},
                b'{"error": "retry"}',
            )
        )
        server.responses.append(
            (200, {"Content-Type": "application/json"}, b'{"stored": true}')
        )
        base_caps = _capabilities()
        workspace_url = server.url(
            f"/simulate/api/harness/conversations/{base_caps.conversation_id}/workspace/"
        )
        caps = base_caps.model_copy(
            update={
                "endpoints": base_caps.endpoints.model_copy(
                    update={"workspace": workspace_url}
                )
            }
        )
        session = requests.Session()
        session.trust_env = False
        try:
            transport = RequestsTransport(session=session)
            orig_request = transport.request

            def _recording_request(*args, **kwargs):
                seen_payloads.append(kwargs.get("data"))
                return orig_request(*args, **kwargs)

            monkeypatch.setattr(transport, "request", _recording_request)
            client = ConversationClient(caps, transport=transport)
            result = asyncio.run(client.checkpoint(tmp_path))
        finally:
            session.close()

    assert result == {"stored": True}
    assert len(seen_payloads) == 2
    if mode in ("in-memory", "rolled-to-disk"):
        for payload in seen_payloads:
            assert not isinstance(payload, (bytes, bytearray))
            assert hasattr(payload, "read")
        if mode == "in-memory":
            assert rollover_calls == 0
        else:
            assert rollover_calls >= 1
    else:
        for payload in seen_payloads:
            assert isinstance(payload, bytes)
    assert len(server.requests) == 2
    for req in server.requests:
        assert req["violations"] == []
        assert req["request_line"].startswith("PUT ")
        assert req["request_line"].endswith(" HTTP/1.1")
        names = [k for k, _ in req["headers"]]
        hdr_map = dict(req["headers"])
        assert "transfer-encoding" not in names
        assert names.count("content-length") == 1
        assert (
            int(hdr_map["content-length"])
            == len(req["body"])
            == int(hdr_map["x-workspace-size"])
        )
        assert (
            hdr_map["x-workspace-digest"]
            == "sha256:" + hashlib.sha256(req["body"]).hexdigest()
        )
    assert server.requests[0]["body"] == server.requests[1]["body"]
    if mode == "rolled-to-disk":
        assert len(server.requests[0]["body"]) > 32
    elif mode == "in-memory":
        assert (
            len(server.requests[0]["body"])
            < hosted_conversation._CHECKPOINT_SPOOL_BYTES
        )
    with tarfile.open(
        fileobj=gzip.GzipFile(fileobj=io.BytesIO(server.requests[0]["body"]))
    ) as archive:
        assert any(m.name.endswith("contract.json") for m in archive.getmembers())


def test_requests_transport_never_sends_both_framings_on_the_socket():
    """Real loopback TCP socket gate for RequestsTransport's CL-strip path:
    streaming non-file-like iterables arrive as chunked-only with no Content-Length."""
    import requests

    from fi.alk.harness.outbound import RequestsTransport

    def chunks():
        yield b"abc"
        yield b"def"

    class IterableChunks:
        def __iter__(self):
            return iter((b"abc", b"def"))

    with _StrictHttp11Server() as server:
        session = requests.Session()
        session.trust_env = False
        try:
            transport = RequestsTransport(session=session)
            for body in (chunks(), IterableChunks()):
                res = transport.request(
                    "PUT",
                    server.url("/upload/"),
                    headers={
                        "Content-Length": "6",
                        "Content-Type": "application/octet-stream",
                    },
                    data=body,
                )
                assert res.status_code == 200
        finally:
            session.close()

    assert len(server.requests) == 2
    for req in server.requests:
        assert req["violations"] == []
        names = [k for k, _ in req["headers"]]
        hdr_map = dict(req["headers"])
        assert hdr_map.get("transfer-encoding") == "chunked"
        assert "content-length" not in names
        assert req["body"] == b"abcdef"


def test_checkpoint_skips_unchanged_digest_when_requested(tmp_path, monkeypatch):
    """skip_if_unchanged=True omits redundant PUTs when the packed archive digest matches
    the last committed checkpoint across wall-clock seconds, and uploads again once workspace
    content changes."""
    import gzip

    from fi.alk.harness.outbound import TransportResponse

    (tmp_path / "contract.json").write_text('{"v": 1}', encoding="utf-8")
    puts: list[str] = []

    class RecordingTransport:
        def request(self, method, url, *, headers, json_body=None, data=None, timeout=30.0):
            puts.append(headers["X-Workspace-Digest"])
            return TransportResponse(
                status_code=200,
                body={"digest": headers["X-Workspace-Digest"], "stored": True},
                headers={},
            )

    now = [1_700_000_000.0]
    monkeypatch.setattr(gzip.time, "time", lambda: now[0])

    client = ConversationClient(_capabilities(), transport=RecordingTransport())
    first = asyncio.run(client.checkpoint(tmp_path, skip_if_unchanged=True))
    now[0] += 10.0
    second = asyncio.run(client.checkpoint(tmp_path, skip_if_unchanged=True))
    assert len(puts) == 1
    assert second == first

    (tmp_path / "contract.json").write_text('{"v": 2}', encoding="utf-8")
    third = asyncio.run(client.checkpoint(tmp_path, skip_if_unchanged=True))
    assert len(puts) == 2
    assert third["digest"] != first["digest"]


def test_checkpoint_retries_transient_put_failures_and_fails_fast_on_definite_4xx(
    tmp_path, monkeypatch
):
    """Transient 5xx/TransportError PUT failures retry with bounded backoff and succeed,
    while definite 4xx (413) fails immediately without retrying."""
    from fi.alk.harness import hosted_conversation
    from fi.alk.harness.hosted_conversation import ConversationTransportError
    from fi.alk.harness.outbound import TransportError, TransportResponse

    (tmp_path / "contract.json").write_text('{"ok": true}', encoding="utf-8")
    monkeypatch.setattr(hosted_conversation, "_INITIAL_BACKOFF_SECONDS", 0.001)
    monkeypatch.setattr(hosted_conversation, "_MAX_BACKOFF_SECONDS", 0.002)

    outcomes: list[object] = [
        TransportError("connection reset"),
        TransportResponse(status_code=503, body=None, headers={}),
        TransportResponse(status_code=200, body={"stored": True}, headers={}),
    ]
    attempts = 0

    class FlakyTransport:
        def request(self, method, url, *, headers, json_body=None, data=None, timeout=30.0):
            nonlocal attempts
            attempts += 1
            nxt = outcomes.pop(0)
            if isinstance(nxt, Exception):
                raise nxt
            return nxt

    client = ConversationClient(_capabilities(), transport=FlakyTransport(), rng=lambda: 0.0)
    assert asyncio.run(client.checkpoint(tmp_path)) == {"stored": True}
    assert attempts == 3

    definite_attempts = 0

    class TooLargeTransport:
        def request(self, method, url, *, headers, json_body=None, data=None, timeout=30.0):
            nonlocal definite_attempts
            definite_attempts += 1
            return TransportResponse(status_code=413, body=None, headers={})

    client2 = ConversationClient(_capabilities(), transport=TooLargeTransport(), rng=lambda: 0.0)
    with pytest.raises(ConversationTransportError, match="HTTP 413"):
        asyncio.run(client2.checkpoint(tmp_path))
    assert definite_attempts == 1


def test_hosted_chat_runtime_debounces_per_tool_checkpoints_but_persists_turn_boundaries(
    tmp_path, monkeypatch
):
    """Rapid consecutive per-tool checkpoints (force=False) are debounced within the
    configured interval, while turn-boundary checkpoints (force=True) always persist."""
    from fi.alk.harness.hosted_chat_entrypoint import (
        _DEFAULT_TOOL_CHECKPOINT_DEBOUNCE_SECONDS,
        HostedChatRuntime,
        _tool_checkpoint_debounce_seconds,
    )

    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "contract.json").write_text('{"v": 1}', encoding="utf-8")

    class CountingClient:
        def __init__(self):
            self.calls = 0

        async def checkpoint(self, ws):
            self.calls += 1
            return {"stored": True, "call": self.calls}

    runtime = HostedChatRuntime.__new__(HostedChatRuntime)
    runtime.workspace = workspace
    runtime.client = CountingClient()
    runtime._checkpoint_lock = asyncio.Lock()
    runtime._last_tool_checkpoint_at = None
    runtime._tool_checkpoint_debounce_seconds = 60.0
    runtime._record_provider_session = lambda: False
    runtime._control_only = lambda: False
    runtime._consolidate_ending_shards = lambda: None

    turn_start = asyncio.run(runtime._checkpoint(force=True))
    first = asyncio.run(runtime._checkpoint(force=False))
    second = asyncio.run(runtime._checkpoint(force=False))
    turn_end = asyncio.run(runtime._checkpoint(force=True))

    assert turn_start == {"stored": True, "call": 1}
    assert first == {"stored": True, "call": 2}
    assert second is None
    assert turn_end == {"stored": True, "call": 3}
    assert runtime.client.calls == 3

    monkeypatch.setenv("ALK_TOOL_CHECKPOINT_DEBOUNCE_SECONDS", "inf")
    assert _tool_checkpoint_debounce_seconds() == _DEFAULT_TOOL_CHECKPOINT_DEBOUNCE_SECONDS
    monkeypatch.setenv("ALK_TOOL_CHECKPOINT_DEBOUNCE_SECONDS", "nan")
    assert _tool_checkpoint_debounce_seconds() == _DEFAULT_TOOL_CHECKPOINT_DEBOUNCE_SECONDS


class _BatchFakeTransport:
    def __init__(
        self, responses: list[TransportResponse | Exception] | None = None
    ) -> None:
        self.calls: list[dict[str, Any]] = []
        self._responses = list(responses or [])
        self._acked = 0

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str],
        json_body: dict[str, Any] | None = None,
        timeout: float = 30.0,
    ) -> TransportResponse:
        self.calls.append({"method": method, "url": url, "json": json_body})
        if self._responses:
            nxt = self._responses.pop(0)
            if isinstance(nxt, Exception):
                raise nxt
            return nxt
        events = (json_body or {}).get("events") or []
        if events:
            self._acked = max(self._acked, max(int(e["sequence"]) for e in events))
        return TransportResponse(
            status_code=200,
            body={"acked_through_sequence": self._acked},
            headers={},
        )


def _make_batch_client(
    responses: list[TransportResponse | Exception] | None = None,
) -> tuple[ConversationClient, _BatchFakeTransport]:
    caps = SimpleNamespace(
        conversation_id="conv-batch-1",
        token="tok-secret",
        turn_context={},
        auth_headers=lambda: {"Authorization": "Bearer tok-secret"},
        endpoints=SimpleNamespace(
            events="https://platform.test/conversations/conv-batch-1/events",
        ),
    )
    transport = _BatchFakeTransport(responses)
    client = ConversationClient(caps, transport=transport, rng=lambda: 1.0)  # type: ignore[arg-type]
    return client, transport


def test_emit_batch_sends_multiple_events_in_single_post() -> None:
    client, transport = _make_batch_client()

    sent = asyncio.run(
        client.emit_batch(
            [
                {
                    "kind": "assistant_delta",
                    "message_id": "msg-1",
                    "stage": "build",
                    "invocation_id": "inv-1",
                    "payload": {"text": "Hello world", "partial": True},
                },
                {
                    "kind": "tool_started",
                    "stage": "build",
                    "invocation_id": "inv-1",
                    "function_call_id": "call-1",
                    "payload": {"tool": "read_file", "label": "Read"},
                },
            ]
        )
    )

    assert len(transport.calls) == 1
    body = transport.calls[0]["json"]
    assert body["schema_version"] == EVENT_SCHEMA_VERSION
    assert [e["kind"] for e in body["events"]] == ["assistant_delta", "tool_started"]
    assert [e["sequence"] for e in body["events"]] == [1, 2]
    assert [e["sequence"] for e in sent] == [1, 2]
    assert client.event_watermark == 2


def test_emit_batch_chunks_above_max_batch_size() -> None:
    from fi.alk.harness.hosted_conversation import _MAX_EVENT_BATCH_SIZE

    client, transport = _make_batch_client()
    total = _MAX_EVENT_BATCH_SIZE + 15
    specs = [
        {"kind": "assistant_delta", "stage": "build", "payload": {"text": f"c{i}"}}
        for i in range(total)
    ]

    sent = asyncio.run(client.emit_batch(specs))

    assert len(transport.calls) == 2
    assert len(transport.calls[0]["json"]["events"]) == _MAX_EVENT_BATCH_SIZE
    assert len(transport.calls[1]["json"]["events"]) == 15
    assert [e["sequence"] for e in sent] == list(range(1, total + 1))
    assert client.event_watermark == total


def test_emit_batch_retries_identical_pending_batch_after_lost_ack(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fi.alk.harness import hosted_conversation

    monkeypatch.setattr(hosted_conversation, "_UNAVAILABLE_BUDGET_SECONDS", 0.05)
    monkeypatch.setattr(hosted_conversation, "_INITIAL_BACKOFF_SECONDS", 0.1)
    client, transport = _make_batch_client(
        responses=[
            TransportError("network reset"),
            TransportResponse(
                status_code=200, body={"acked_through_sequence": 2}, headers={}
            ),
            TransportResponse(
                status_code=200, body={"acked_through_sequence": 3}, headers={}
            ),
        ]
    )
    batch = [
        {"kind": "assistant_delta", "stage": "build", "payload": {"text": "a"}},
        {"kind": "tool_started", "stage": "build", "payload": {"tool": "t"}},
    ]

    with pytest.raises(ConversationTransportError):
        asyncio.run(client.emit_batch(batch))

    third = asyncio.run(
        client.emit("tool_result", stage="build", payload={"tool": "t"})
    )

    assert len(transport.calls) == 3
    first_events = transport.calls[0]["json"]["events"]
    retried_events = transport.calls[1]["json"]["events"]
    assert len(retried_events) == 2
    assert [e["sequence"] for e in retried_events] == [1, 2]
    assert [e["event_id"] for e in first_events] == [
        e["event_id"] for e in retried_events
    ]
    assert [e["digest"] for e in first_events] == [e["digest"] for e in retried_events]
    assert third["sequence"] == 3
    assert client.event_watermark == 3


def test_emit_batch_hashes_long_function_call_id() -> None:
    client, transport = _make_batch_client()
    long_id = "x" * 300

    sent = asyncio.run(
        client.emit_batch(
            [
                {
                    "kind": "tool_started",
                    "stage": "build",
                    "function_call_id": long_id,
                    "payload": {"tool": "t"},
                }
            ]
        )
    )

    assert len(sent[0]["function_call_id"]) <= 255
    assert sent[0]["function_call_id"].startswith("call-")
    assert len(transport.calls) == 1


def test_emit_batch_preserves_valid_events_when_mixed_batch_is_rejected() -> None:
    from fi.alk.harness.hosted_conversation import _RejectedRequest

    client, transport = _make_batch_client(
        responses=[
            TransportResponse(
                status_code=413,
                body={"detail": "payload too large"},
                headers={},
            ),
            TransportResponse(
                status_code=200,
                body={"acked_through_sequence": 1},
                headers={},
            ),
            TransportResponse(
                status_code=413,
                body={"detail": "tool_result too large"},
                headers={},
            ),
        ]
    )

    with pytest.raises(_RejectedRequest):
        asyncio.run(
            client.emit_batch(
                [
                    {
                        "kind": "assistant_delta",
                        "message_id": "msg-1",
                        "stage": "build",
                        "payload": {"text": "kept text", "partial": True},
                    },
                    {
                        "kind": "tool_result",
                        "stage": "build",
                        "payload": {"tool": "read_file", "text": "oversized"},
                    },
                ]
            )
        )

    assert len(transport.calls) == 3
    assert [e["kind"] for e in transport.calls[0]["json"]["events"]] == [
        "assistant_delta",
        "tool_result",
    ]
    assert [e["kind"] for e in transport.calls[1]["json"]["events"]] == [
        "assistant_delta"
    ]
    assert transport.calls[1]["json"]["events"][0]["payload"]["text"] == "kept text"
    assert [e["kind"] for e in transport.calls[2]["json"]["events"]] == ["tool_result"]
    assert client.event_watermark == 1


def _make_batched_pump_runtime(
    tmp_path: Path,
    *,
    responses: list[TransportResponse | Exception] | None = None,
    flush_window: float = 1.0,
    max_bytes: int = 2048,
) -> tuple[Any, _BatchFakeTransport]:
    from unittest.mock import MagicMock

    from fi.alk.harness.hosted_chat_entrypoint import HostedChatRuntime

    client, transport = _make_batch_client(responses)
    runtime = HostedChatRuntime.__new__(HostedChatRuntime)
    runtime.workspace = tmp_path / "ws"
    runtime.workspace.mkdir(parents=True, exist_ok=True)
    runtime.client = client
    runtime.conversation = SimpleNamespace(stage_name="build")  # type: ignore[assignment]
    runtime._offered_tools = MagicMock(return_value=None)  # type: ignore[method-assign]
    runtime._unoffered_calls = set()
    runtime._tool_names = {}
    runtime._nudge = None
    runtime._nudge_dirty = False
    runtime._last_health = ""
    runtime._terminal_turn_failure = None
    runtime._checkpoint_lock = asyncio.Lock()
    runtime._checkpoint = MagicMock(  # type: ignore[method-assign]
        side_effect=lambda **_kw: asyncio.sleep(0, result=None)
    )
    runtime._delta_flush_window_seconds = flush_window
    runtime._delta_flush_max_bytes = max_bytes
    return runtime, transport


def test_pump_events_batches_coalesced_delta_with_tool_started_in_one_post(
    tmp_path: Path,
) -> None:
    from fi.alk.harness.session import RESULT, TEXT, TOOL, Event

    runtime, transport = _make_batched_pump_runtime(tmp_path)
    chunks = [f"part{i} " for i in range(15)]

    async def _run() -> None:
        queue: asyncio.Queue[Event | None] = asyncio.Queue()
        for piece in chunks:
            queue.put_nowait(
                Event(kind=TEXT, text=piece, detail={"stage": "build", "partial": True})
            )
        queue.put_nowait(
            Event(
                kind=TOOL,
                tool="read_file",
                detail={"stage": "build", "call_id": "call-1", "label": "Read"},
            )
        )
        queue.put_nowait(
            Event(
                kind=RESULT,
                text="ok",
                detail={"stage": "build", "call_id": "call-1"},
            )
        )
        queue.put_nowait(None)
        await runtime._pump_events(
            queue,
            assistant_message_id="msg-batch",
            fallback_invocation_id="inv-1",
            emitted_text=[],
            turn_failures=[],
        )

    asyncio.run(_run())

    assert len(transport.calls) == 2
    first_batch = transport.calls[0]["json"]["events"]
    assert [e["kind"] for e in first_batch] == ["assistant_delta", "tool_started"]
    assert first_batch[0]["payload"]["text"] == "".join(chunks)
    second_batch = transport.calls[1]["json"]["events"]
    assert [e["kind"] for e in second_batch] == ["tool_result"]


def test_pump_events_batches_coalesced_delta_with_stage_change_in_one_post(
    tmp_path: Path,
) -> None:
    from fi.alk.harness.session import TEXT, Event

    runtime, transport = _make_batched_pump_runtime(tmp_path)

    async def _run() -> None:
        queue: asyncio.Queue[Event | None] = asyncio.Queue()
        queue.put_nowait(
            Event(kind=TEXT, text="planning ", detail={"stage": "build", "partial": True})
        )
        queue.put_nowait(
            Event(kind=TEXT, text="done.", detail={"stage": "verify", "partial": True})
        )
        queue.put_nowait(None)
        await runtime._pump_events(
            queue,
            assistant_message_id="msg-stage",
            fallback_invocation_id="inv-1",
            emitted_text=[],
            turn_failures=[],
        )

    asyncio.run(_run())

    assert len(transport.calls) == 2
    assert [e["kind"] for e in transport.calls[0]["json"]["events"]] == [
        "assistant_delta",
        "stage_changed",
    ]
    assert transport.calls[0]["json"]["events"][0]["payload"]["text"] == "planning "
    assert [e["kind"] for e in transport.calls[1]["json"]["events"]] == [
        "assistant_delta"
    ]
    assert transport.calls[1]["json"]["events"][0]["payload"]["text"] == "done."


def test_pump_events_flushes_promptly_on_done_error_before_eof(tmp_path: Path) -> None:
    import time

    from fi.alk.harness.session import DONE, TEXT, Event

    runtime, transport = _make_batched_pump_runtime(tmp_path, flush_window=5.0)
    turn_failures: list[str] = []

    async def _run() -> float:
        queue: asyncio.Queue[Event | None] = asyncio.Queue()
        pump_task = asyncio.create_task(
            runtime._pump_events(
                queue,
                assistant_message_id="msg-err",
                fallback_invocation_id="inv-1",
                emitted_text=[],
                turn_failures=turn_failures,
            )
        )
        start = time.monotonic()
        queue.put_nowait(
            Event(
                kind=TEXT,
                text="partial output ",
                detail={"stage": "build", "partial": True},
            )
        )
        queue.put_nowait(
            Event(
                kind=DONE,
                detail={"stage": "build", "outcome": "failed", "error": "boom"},
            )
        )
        await queue.join()
        elapsed = time.monotonic() - start
        # Buffered delta must have been flushed immediately by DONE before EOF (None).
        assert len(transport.calls) == 1
        assert transport.calls[0]["json"]["events"][0]["kind"] == "assistant_delta"
        assert (
            transport.calls[0]["json"]["events"][0]["payload"]["text"]
            == "partial output "
        )
        queue.put_nowait(None)
        await pump_task
        return elapsed

    elapsed = asyncio.run(_run())
    assert elapsed < 1.0
    assert turn_failures == ["boom"]


def test_pump_events_preserves_delta_when_mixed_tool_result_batch_is_rejected(
    tmp_path: Path,
) -> None:
    from fi.alk.harness.session import RESULT, TEXT, Event

    runtime, transport = _make_batched_pump_runtime(
        tmp_path,
        responses=[
            TransportResponse(
                status_code=413, body={"detail": "batch too large"}, headers={}
            ),
            TransportResponse(
                status_code=200, body={"acked_through_sequence": 1}, headers={}
            ),
            TransportResponse(
                status_code=413, body={"detail": "result too large"}, headers={}
            ),
        ],
    )

    async def _run() -> None:
        queue: asyncio.Queue[Event | None] = asyncio.Queue()
        queue.put_nowait(
            Event(kind=TEXT, text="saved delta ", detail={"stage": "build", "partial": True})
        )
        queue.put_nowait(
            Event(
                kind=RESULT,
                text="oversized payload",
                detail={"stage": "build", "call_id": "call-big"},
            )
        )
        queue.put_nowait(None)
        await runtime._pump_events(
            queue,
            assistant_message_id="msg-reject",
            fallback_invocation_id="inv-1",
            emitted_text=[],
            turn_failures=[],
        )

    asyncio.run(_run())

    # Batch rejected -> fallback delivered assistant_delta (seq 1), tool_result rejected without losing delta.
    assert len(transport.calls) == 3
    assert [e["kind"] for e in transport.calls[0]["json"]["events"]] == [
        "assistant_delta",
        "tool_result",
    ]
    assert [e["kind"] for e in transport.calls[1]["json"]["events"]] == [
        "assistant_delta"
    ]
    assert transport.calls[1]["json"]["events"][0]["payload"]["text"] == "saved delta "
    assert runtime.client.event_watermark == 1
