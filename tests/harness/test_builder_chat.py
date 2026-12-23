from __future__ import annotations

import ast
import asyncio
import functools
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fi.alk.harness import builder
from fi.alk.harness.chat_policy import load_chat_policy
from fi.alk.harness.hosted_chat_entrypoint import BuilderConversation, HostedChatRuntime
from fi.alk.harness.hosted_conversation import (
    ConversationCapabilities,
    ConversationClient,
    ConversationTransportError,
)
from fi.alk.harness.session import Event as RuntimeEvent


def _capabilities() -> ConversationCapabilities:
    conversation_id = "4f1ddaa9-569e-4ddd-bef0-74926bb42b16"
    prefix = f"https://platform.example/simulate/api/harness/conversations/{conversation_id}"
    names = ("commands", "events", "rerun", "adjust", "workspace", "session_store")
    endpoints = {name: f"{prefix}/{name.replace('_', '-')}/" for name in names}
    endpoints["run_status"] = f"{prefix}/run-status/"
    endpoints["session_store_append"] = f"{prefix}/session-store/append/"
    return ConversationCapabilities.model_validate(
        {
            "schema_version": "futureagi.harness-conversation.v1",
            "conversation_id": conversation_id,
            "job_id": "job-1",
            "token": "token",
            "fence": "fence",
            "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat(),
            "identity": {"app_name": "alk-harness", "user_id": "conversation-user"},
            "turn_context": {"conversation_id": conversation_id, "stage": "builder"},
            "endpoints": endpoints,
        }
    )


class BuilderClient:
    def __init__(self, *, applied: bool = True):
        self.capabilities = _capabilities()
        self.turn_context = self.capabilities.turn_context
        self.command_watermark = 0
        self.events: list[dict] = []
        self.checkpoints = 0
        self.published: list[str] = []
        self.queries: list[dict] = []
        self.applied = applied

    async def commands(self):
        return []

    async def emit(self, kind, **kwargs):
        self.events.append({"kind": kind, **kwargs})
        acknowledged = kwargs.get("acknowledge_through")
        if acknowledged is not None:
            self.command_watermark = max(self.command_watermark, acknowledged)
        return self.events[-1]

    async def checkpoint(self, workspace):
        self.checkpoints += 1
        return {"digest": f"sha256:{self.checkpoints:064x}", "size": 1}

    async def publish(self, digest):
        self.published.append(digest)
        if not self.applied:
            return {"applied": False, "code": "conversation_checkpoint_invalid", "message": "bad"}
        return {
            "applied": True,
            "revision": "sha256:new",
            "scenario_count": 41,
            "added": [{"number": 41, "name": "late_driver"}],
            "removed": [],
            "changed": [],
        }

    async def scenarios(self, query):
        self.queries.append(query)
        return {"rows": [{"number": 7, "name": "seven"}, {"number": 12, "name": "twelve"}]}

    async def append_session(self, key, entries):
        return None

    async def load_session(self, key):
        return {"entries": []}


class EditingConversation(BuilderConversation):
    """A builder whose model writes one scenario file and never calls save_changes."""

    def __init__(self, workspace: Path, *, writes: bool):
        super().__init__(lambda: None)
        self.workspace = workspace
        self.writes = writes
        self.messages: list[str] = []

    async def say(self, message, on_event=None):
        self.messages.append(message)
        if self.writes:
            (self.workspace / "scenarios" / "late_driver").mkdir(parents=True)
            (self.workspace / "scenarios" / "late_driver" / "scenario.json").write_text("{}")
        on_event(RuntimeEvent(kind="text", text="Added it.", detail={"stage": "builder"}))


def _runtime(tmp_path: Path, client: BuilderClient, monkeypatch, *, closing: bool = False) -> HostedChatRuntime:
    monkeypatch.setenv("ALK_HARNESS", "vertex-gemini")
    monkeypatch.setenv("ALK_GOOGLE_ADK_EXPLICITLY_APPROVED_BY_USER", "1")
    (tmp_path / "scenarios" / "one").mkdir(parents=True, exist_ok=True)
    (tmp_path / "scenarios" / "one" / "scenario.json").write_text("{}")
    # These stub folders are not real scenarios; a test about one a run cannot load says so itself.
    monkeypatch.setattr("fi.alk.harness.bundle_author_v2.scenario_seal_problems", lambda root: {})
    policy = tmp_path / "policy.yaml"
    policy.write_text("schema_version: 1\nharness_chat:\n  enabled: true\n", encoding="utf-8")
    runtime = HostedChatRuntime(
        client=client,  # type: ignore[arg-type]
        policy=load_chat_policy(policy),
        workspace=tmp_path,
        source=tmp_path,
        job={"metadata": {"agent_name": "demo"}, "scenario_count": 1},
    )
    if not closing:
        # The closing status line has its own tests; these read the reply the model wrote.
        runtime._closing_status = lambda: ""  # type: ignore[method-assign]
    return runtime


def _turn(runtime: HostedChatRuntime, payload: dict) -> None:
    command = {"sequence": 1, "message_id": "m-1", "kind": "user_message", "payload": payload}
    asyncio.run(runtime._handle(command))


def _reply(client: BuilderClient) -> str:
    return next(e for e in client.events if e["kind"] == "assistant_message")["payload"]["text"]


def test_selected_rows_reach_the_builder_by_tab_number(tmp_path, monkeypatch):
    client = BuilderClient()
    runtime = _runtime(tmp_path, client, monkeypatch)
    conversation = EditingConversation(tmp_path, writes=False)
    runtime.conversation = conversation
    runtime._mint_published()

    _turn(runtime, {"content": "make these harder", "scenario_ids": ["a", "b"]})

    assert client.queries == [{"ids": ["a", "b"], "page_size": 100}]
    assert conversation.messages == [
        "[Selected on the Scenarios tab (2): #7 seven, #12 twelve]\n\nmake these harder"
    ]
    assert client.published == []


def test_unsaved_changes_are_published_and_reported_by_number(tmp_path, monkeypatch):
    client = BuilderClient()
    runtime = _runtime(tmp_path, client, monkeypatch)
    runtime.conversation = EditingConversation(tmp_path, writes=True)
    runtime._mint_published()
    monkeypatch.setattr("fi.alk.harness.bundle_author_v2.reseal_scenarios", lambda root: None)

    _turn(runtime, {"content": "add one"})

    assert len(client.published) == 1
    assert "Put under Unsaved changes: added #41 late_driver" in _reply(client)
    basis = json.loads((tmp_path / ".futureagi-authoring-basis.json").read_text())
    assert basis == {"authoring_revision": "sha256:new"}
    # Saved once; nothing is left for the next turn to publish again.
    assert asyncio.run(runtime._save_changes())["unchanged"] is True


def test_a_change_to_the_world_data_alone_is_saved(tmp_path, monkeypatch):
    client = BuilderClient()
    runtime = _runtime(tmp_path, client, monkeypatch)
    (tmp_path / "world.sqlite").write_bytes(b"before")
    runtime._mint_published()
    monkeypatch.setattr("fi.alk.harness.bundle_author_v2.reseal_scenarios", lambda root: None)

    (tmp_path / "world.sqlite").write_bytes(b"after")
    result = asyncio.run(runtime._save_changes())

    assert result.get("unchanged") is not True
    assert len(client.published) == 1


def test_a_change_to_the_cast_alone_is_saved(tmp_path, monkeypatch):
    client = BuilderClient()
    runtime = _runtime(tmp_path, client, monkeypatch)
    runtime._mint_published()
    monkeypatch.setattr(
        "fi.alk.harness.bundle_author_v2.reseal_scenarios", lambda root: None
    )

    (tmp_path / "actors.json").write_text(
        '{"actors": [{"id": "reviewer", "name": "Robin"}]}\n', encoding="utf-8"
    )
    result = asyncio.run(runtime._save_changes())

    assert result.get("unchanged") is not True
    assert len(client.published) == 1


def _routed_composition(root: Path):
    """Two of the clinic's scenarios as a tool_routed composition's suite, with its working copy."""
    import shutil
    from types import SimpleNamespace

    from fi.alk.environments import clinic_scheduling
    from fi.alk.harness.composition_edit import Composition
    from fi.alk.harness.folder import read_folder
    from fi.alk.harness.releases import BindingMode, SuiteScenario

    source = Path(clinic_scheduling.__file__).parent / "suite"
    suite_root, workspace = root / "suite", root / "workspace"
    folders = sorted(path.name for path in (source / "scenarios").iterdir() if path.is_dir())[:2]
    for target in (suite_root, workspace):
        for name in folders:
            shutil.copytree(source / "scenarios" / name, target / "scenarios" / name)
        for name in ("sub_goals.json", "simulator_prompt.md"):
            shutil.copyfile(source / name, target / name)
    (workspace / "trajectories.json").write_text("{}\n", encoding="utf-8")
    entries = [
        SuiteScenario(key=read_folder(suite_root, name).scenario_key, path=f"scenarios/{name}", origin="base")
        for name in folders
    ]
    return Composition(
        workspace=workspace,
        document={},
        environments=[],
        environment_root=Path(),
        suite_root=suite_root,
        suite=SimpleNamespace(scenarios=entries),
        binding=SimpleNamespace(mode=BindingMode.TOOL_ROUTED, agent_tools=[SimpleNamespace(name="book_visit")]),
        policy=None,
    )


def test_a_trajectory_written_for_an_unedited_scenario_is_a_change_to_save(tmp_path):
    from fi.alk.harness.composition_edit import plan_change
    from fi.alk.harness.releases import ScenarioOrigin

    composition = _routed_composition(tmp_path)
    assert plan_change(composition) is None
    key = composition.suite.scenarios[0].key

    ok, said = composition.write_trajectory(key, [{"tool": "book_visit", "arguments": {"slot": "09:00"}}])

    assert ok, said
    plan = plan_change(composition)
    # No scenario changed: the child suite carries them all, and the binding is proved again.
    assert plan is not None
    assert (plan.added, plan.changed, plan.removed) == ([], [], [])
    assert all(entry.origin is ScenarioOrigin.BASE for entry in plan.entries)


def test_a_replaced_trajectory_is_a_change_and_the_same_one_is_not(tmp_path):
    from fi.alk.harness.composition_edit import plan_change

    published = [{"tool": "book_visit", "arguments": {"slot": "09:00", "confirmed": True}}]
    composition = _routed_composition(tmp_path)
    key = composition.suite.scenarios[0].key
    # The platform delivered a proved trajectory for the scenario.
    (composition.workspace / "trajectories.json").write_text(json.dumps({key: published}), encoding="utf-8")

    assert composition.write_trajectory(key, published)[0]
    assert plan_change(composition) is None

    # The agent's argument format changed: 1 is not true.
    assert composition.write_trajectory(key, [{"tool": "book_visit", "arguments": {"slot": "09:00", "confirmed": 1}}])[0]
    assert plan_change(composition) is not None

    assert composition.write_trajectory(key, [{"tool": "book_visit", "arguments": {"slot": "10:30"}}])[0]
    assert plan_change(composition) is not None


def test_a_composition_save_with_only_a_new_trajectory_is_sealed_not_unchanged(tmp_path, monkeypatch):
    from contextlib import contextmanager

    client = BuilderClient()
    runtime = _runtime(tmp_path / "chat", client, monkeypatch)
    composition = _routed_composition(tmp_path / "composition")
    runtime.composition = composition
    assert composition.write_trajectory(
        composition.suite.scenarios[0].key, [{"tool": "book_visit", "arguments": {"slot": "09:00"}}]
    )[0]
    sealed: list = []

    @contextmanager
    def cluster():
        yield "postgresql://scratch"

    monkeypatch.setattr("fi.alk.harness.adaptation.scratch_postgres.scratch_cluster", cluster)
    monkeypatch.setattr(
        "fi.alk.harness.composition_edit.seal_change",
        lambda plan, *, postgres_dsn: sealed.append(plan) or {"suite": "sha256:child"},
    )

    result = asyncio.run(runtime._seal_composition())

    # None: the change is ready to publish. Before, it reported the suite unchanged and sealed nothing.
    assert result is None
    assert len(sealed) == 1


def test_the_closing_status_line_says_what_is_saved_and_never_guesses(tmp_path, monkeypatch):
    client = BuilderClient()
    runtime = _runtime(tmp_path, client, monkeypatch, closing=True)
    runtime._mint_published()
    monkeypatch.setattr("fi.alk.harness.bundle_author_v2.reseal_scenarios", lambda root, skip=None: None)
    assert runtime._saved_state() == "none"
    (tmp_path / "scenarios" / "one" / "scenario.json").write_text('{"changed": 1}')
    assert runtime._saved_state() == "unsaved"
    # A lost marker is not knowledge that everything is saved, and nothing writes one in its place.
    (tmp_path / ".futureagi-published.json").unlink()
    assert runtime._saved_state() == "unknown" and runtime._published_fingerprint() == ""
    assert not (tmp_path / ".futureagi-published.json").exists()
    # A save that leaves a scenario unapplied says so, rather than saved.
    monkeypatch.setattr(
        "fi.alk.harness.bundle_author_v2.scenario_seal_problems", lambda root: {"one": "its seed does not load"}
    )
    client.publish = _publish_with_failed(client)
    assert asyncio.run(runtime._save_changes())["applied"] is True
    assert runtime._saved_state() == "published"
    # Where the page's own state is not read, it is said as what this chat did, with no instruction.
    assert runtime._closing_status().endswith(
        "This chat put its changes under Unsaved changes, except 1 scenarios that could not be applied."
    )
    # The page still holds them: the instruction. The page holds none (saved or discarded there): nothing said.
    assert runtime._closing_status({"drafts": {"scenarios": {"summary": "1 removed"}}}).endswith(
        "Changes from this chat are under Unsaved changes; Validate, then Save to keep them as a new version, except "
        "1 scenarios that could not be applied."
    )
    assert runtime._closing_status({"drafts": {"scenarios": None, "world": None}}) == "Status: 0 scenarios."


def test_a_suite_with_every_scenario_dropped_still_closes_with_its_status(tmp_path, monkeypatch):
    from types import SimpleNamespace

    runtime = _runtime(tmp_path, BuilderClient(), monkeypatch, closing=True)
    runtime._mint_published()
    runtime.conversation = SimpleNamespace(stage=SimpleNamespace(kept=[]))
    assert runtime._closing_status().startswith("Status: 0 scenarios")
    # With no suite on disk either, there is nothing to report yet.
    import shutil

    shutil.rmtree(tmp_path / "scenarios")
    runtime.conversation = SimpleNamespace(stage=SimpleNamespace())
    assert runtime._closing_status() == ""


def _publish_with_failed(client):
    async def publish(digest, failed_scenarios=None):
        client.published.append(digest)
        return {"applied": True, "scenario_count": 1, "added": [], "removed": [], "changed": []}

    return publish


def test_the_reply_the_platform_stores_ends_with_the_status_line_even_after_only_tool_calls(tmp_path, monkeypatch):
    from fi.alk.harness.scenario import Scenario
    from fi.alk.harness.scenario_tools import write_scenarios
    from fi.alk.harness.catalogue import Catalogue

    client = BuilderClient()
    runtime = _runtime(tmp_path, client, monkeypatch, closing=True)
    import shutil

    shutil.rmtree(tmp_path / "scenarios")
    write_scenarios([Scenario(name="refund_ok"), Scenario(name="refund_late")], tmp_path, Catalogue(sub_goals=[]))
    (tmp_path / ".futureagi-published.json").unlink()
    runtime._mint_published()

    class ToolsOnly(EditingConversation):
        async def say(self, message, on_event=None):
            on_event(RuntimeEvent(kind="tool", tool="mcp__x__find_scenarios", detail={"call_id": "f"}))

    # The builder's session has not opened a stage that lists the suite: the line is read from the files.
    runtime.conversation = ToolsOnly(tmp_path, writes=False)
    _turn(runtime, {"content": "is everything saved?"})

    assert _reply(client) == (
        "Status: 2 scenarios. No changes in this chat."
    )


def test_a_status_line_that_cannot_be_read_never_costs_the_reply(tmp_path, monkeypatch):
    client = BuilderClient()
    runtime = _runtime(tmp_path, client, monkeypatch, closing=True)
    runtime._mint_published()

    def unreadable():
        raise OSError("a file vanished mid-read")

    runtime._closing_status = unreadable  # type: ignore[method-assign]
    runtime.conversation = EditingConversation(tmp_path, writes=False)
    _turn(runtime, {"content": "anything"})
    assert _reply(client) == "Added it."


def test_a_working_copy_carried_on_from_earlier_turns_is_never_minted_as_saved(tmp_path, monkeypatch):
    runtime = _runtime(tmp_path, BuilderClient(), monkeypatch, closing=True)
    (tmp_path / ".futureagi-published.json").unlink()
    (tmp_path / ".futureagi-conversation.json").write_text("{}", encoding="utf-8")
    runtime._mint_published()
    assert runtime._saved_state() == "unknown"
    # A fresh open from the environment, with no turn run here yet, is what the environment holds.
    (tmp_path / ".futureagi-conversation.json").unlink()
    runtime._mint_published()
    assert runtime._saved_state() == "none"


def test_the_chat_reads_a_removed_case_from_the_platform_by_its_exact_key(tmp_path, monkeypatch):
    client = BuilderClient()
    runtime = _runtime(tmp_path, client, monkeypatch)

    async def scenarios(query):
        client.queries.append(query)
        return {"removed": [{"scenario_key": "lookup_order"}, {"scenario_key": "lookup_order_2"}]}

    client.scenarios = scenarios
    assert asyncio.run(runtime._removed_with_key("lookup_order")) == [{"scenario_key": "lookup_order"}]
    assert client.queries == [{"removed": True}]


def test_the_closing_line_carries_the_scenarios_tab_s_own_counts(tmp_path, monkeypatch):
    client = BuilderClient()
    runtime = _runtime(tmp_path, client, monkeypatch, closing=True)
    (tmp_path / ".futureagi-published.json").unlink()
    runtime._mint_published()

    async def overview():
        return {"lifecycle_counts": {"proved": 4, "kept_as_written": 0, "not_proved": 2}}

    client.overview = overview
    runtime.conversation = EditingConversation(tmp_path, writes=False)
    _turn(runtime, {"content": "how many are proved?"})
    assert _reply(client).endswith(
        "On the Scenarios tab: 4 proved, 0 kept as written, 2 not proved. No changes in this chat."
    )


def test_a_marker_written_by_an_older_publish_still_reads_as_published(tmp_path, monkeypatch):
    import json

    runtime = _runtime(tmp_path, BuilderClient(), monkeypatch, closing=True)
    (tmp_path / ".futureagi-published.json").write_text(
        json.dumps({"fingerprint": runtime._environment_fingerprint(), "unapplied": 0}), encoding="utf-8"
    )
    assert runtime._saved_state() == "published"


def test_a_build_finishing_turn_shows_the_tab_s_counts_alone_when_the_platform_sends_them(tmp_path, monkeypatch):
    import json

    client = BuilderClient()
    runtime = _runtime(tmp_path, client, monkeypatch, closing=True)
    runtime._mint_published()

    async def overview():
        return {"lifecycle_counts": {"proved": 5, "kept_as_written": 0, "not_proved": 2}}

    client.overview = overview

    class Finishing(EditingConversation):
        async def say(self, message, on_event=None):
            counts = {"proved": 0, "kept_as_written": 7, "not_proved": 0}
            (self.workspace / ".futureagi-build-finished.json").write_text(json.dumps({"proofs": counts}))
            on_event(RuntimeEvent(kind="text", text="Finished.", detail={"stage": "builder"}))

    runtime.conversation = Finishing(tmp_path, writes=False)
    _turn(runtime, {"content": "finish"})
    reply = _reply(client)
    assert "Proof counts:" not in reply and "On the Scenarios tab: 5 proved, 0 kept as written, 2 not proved." in reply


def test_a_rejected_publish_is_never_reported_as_done(tmp_path, monkeypatch):
    client = BuilderClient(applied=False)
    runtime = _runtime(tmp_path, client, monkeypatch)
    runtime.conversation = EditingConversation(tmp_path, writes=True)
    runtime._mint_published()
    monkeypatch.setattr("fi.alk.harness.bundle_author_v2.reseal_scenarios", lambda root: None)

    _turn(runtime, {"content": "add one"})

    assert "These changes are NOT under Unsaved changes: bad." in _reply(client)
    assert not (tmp_path / ".futureagi-authoring-basis.json").exists()


def test_a_failed_reseal_keeps_the_change_as_a_draft(tmp_path, monkeypatch):
    client = BuilderClient()
    runtime = _runtime(tmp_path, client, monkeypatch)
    runtime.conversation = EditingConversation(tmp_path, writes=True)
    runtime._mint_published()

    def fails(root):
        raise RuntimeError("seed import failed")

    monkeypatch.setattr("fi.alk.harness.bundle_author_v2.reseal_scenarios", fails)

    _turn(runtime, {"content": "edit the world"})

    assert client.published == []
    reply = next(e for e in client.events if e["kind"] == "assistant_message")
    assert "stay in this chat's working copy and are NOT under Unsaved changes" in reply["payload"]["text"]
    assert "seed import failed" in reply["payload"]["text"]
    kinds = [event["kind"] for event in client.events]
    # The turn completes and its checkpoint is promoted as the chat's draft.
    assert "checkpoint_committed" in kinds
    assert client.events[-1]["kind"] == "turn_completed"
    assert client.events[-1]["payload"]["outcome"] != "failed"


def test_read_only_tools_skip_the_workspace_checkpoint(tmp_path, monkeypatch):
    client = BuilderClient()
    runtime = _runtime(tmp_path, client, monkeypatch)
    runtime._mint_published()

    class ReadingConversation(EditingConversation):
        async def say(self, message, on_event=None):
            for name in ("find_scenarios", "submit_scenario"):
                on_event(
                    RuntimeEvent(
                        kind="tool", tool=f"mcp__x__{name}", detail={"call_id": name}
                    )
                )
            on_event(RuntimeEvent(kind="text", text="ok", detail={}))

    runtime.conversation = ReadingConversation(tmp_path, writes=False)
    _turn(runtime, {"content": "look"})

    # One before the turn, one for the write, one at the end; none for the read.
    assert client.checkpoints == 3


class PackFailingClient(BuilderClient):
    """A client whose workspace pack fails on the checkpoints named, as when a file shrinks mid-pack."""

    def __init__(self, failing: set[int]):
        super().__init__()
        self.failing = failing

    async def checkpoint(self, workspace):
        self.checkpoints += 1
        if self.checkpoints in self.failing:
            raise OSError("unexpected end of data")
        return {"digest": f"sha256:{self.checkpoints:064x}", "size": 1}


def test_a_checkpoint_whose_pack_fails_leaves_the_pump_running_for_the_next_one(
    tmp_path, monkeypatch
):
    client = PackFailingClient(failing={1})
    runtime = _runtime(tmp_path, client, monkeypatch)
    queue: asyncio.Queue = asyncio.Queue()
    for name in ("submit_scenario", "edit_scenario"):
        queue.put_nowait(RuntimeEvent(kind="tool", tool=f"mcp__x__{name}", detail={"call_id": name}))
    queue.put_nowait(RuntimeEvent(kind="text", text="Both kept.", detail={}))
    queue.put_nowait(None)
    said: list[str] = []

    asyncio.run(
        runtime._pump_events(
            queue,
            assistant_message_id="a-1",
            fallback_invocation_id="turn-1",
            emitted_text=said,
            turn_failures=[],
        )
    )

    assert client.checkpoints == 2
    committed = [e for e in client.events if e["kind"] == "checkpoint_committed"]
    assert [e["payload"]["digest"] for e in committed] == [f"sha256:{2:064x}"]
    assert said == ["Both kept."]


def test_a_turn_whose_pump_failed_still_sends_its_reply_and_completes(tmp_path, monkeypatch):
    # The turn's opening checkpoint is the first; the write's, packed by the pump, fails.
    client = PackFailingClient(failing={2})
    runtime = _runtime(tmp_path, client, monkeypatch)
    runtime._mint_published()

    class WritingConversation(EditingConversation):
        async def say(self, message, on_event=None):
            on_event(RuntimeEvent(kind="tool", tool="mcp__x__edit_scenario", detail={"call_id": "e"}))
            on_event(RuntimeEvent(kind="text", text="Edited it.", detail={}))

    runtime.conversation = WritingConversation(tmp_path, writes=False)
    _turn(runtime, {"content": "make it harder"})

    assert _reply(client) == "Edited it."
    completed = [e for e in client.events if e["kind"] == "turn_completed"]
    assert [e["payload"]["outcome"] for e in completed] == ["success"]
    assert client.checkpoints == 3


def test_older_platforms_without_builder_endpoints_still_load(monkeypatch):
    body = _capabilities().model_dump(mode="json")
    capabilities = ConversationCapabilities.model_validate(body)
    client = ConversationClient(capabilities)
    with pytest.raises(ConversationTransportError, match="does not offer"):
        asyncio.run(client.scenarios({}))


def test_every_skill_is_loadable_by_the_builder_except_its_own():
    index = builder.skill_index()
    assert "write-scenarios" in index and "write-variations" in index and "platform" in index
    assert builder.BUILDER not in index
    assert all(index.values())


def test_write_variations_skill_is_indexed_and_loads_without_write_scenarios(tmp_path):
    from fi.alk.harness.contract import AgentContract

    index = builder.skill_index()
    assert "write-variations" in index and index["write-variations"]

    contract = AgentContract(agent="demo", modality="chat")
    server = builder.knowledge_server(contract, tmp_path)
    read_skill = next(one for one in server.tools if one.name == "read_skill")

    reply = asyncio.run(read_skill.handler({"name": "write-variations"}))

    assert not reply.get("is_error")
    text = reply["content"][0]["text"]
    assert len(text.splitlines()) <= 80
    assert "aim_for" in text and "scenario_writer" in text and "save_changes" in text
    assert "variations=True" in text
    aim_for_calls = re.findall(r"aim_for\([^)]*\)", text)
    assert aim_for_calls and all("variations=True" in call for call in aim_for_calls)
    assert "reuse" in text.lower()
    assert "## Before you submit" not in text
    assert "What a scenario is" not in text


def test_the_brief_gives_each_recent_run_its_reason_code_from_failure_else_public_failure(tmp_path):
    from fi.alk.harness.contract import AgentContract

    def recent_runs_line(*runs: dict) -> str:
        overview = {"scenario_count": 1, "recent_runs": list(runs)}
        brief = builder.environment_brief(AgentContract(agent="demo", modality="chat"), tmp_path, overview)
        return next(line for line in brief.splitlines() if line.startswith("- Recent runs: "))

    def run(run_id: str, **reasons) -> dict:
        return {"run_id": run_id, "state": "failed", "completed": 1, "failed": 2, "calls": 3, **reasons}

    counts = "failed (1 done, 2 failed of 3 calls)"

    # The run's own failure names the code, ahead of the one the audience is shown.
    assert recent_runs_line(
        run("run00001", failure={"code": "agent_unreachable"}, public_failure={"code": "setup_failed"})
    ) == f"- Recent runs: run00001 {counts}, agent_unreachable"
    # A run served to a customer audience has no failure; its public failure names the code.
    assert recent_runs_line(
        run("run00002", failure=None, public_failure={"code": "setup_failed", "message": "The run could not start."})
    ) == f"- Recent runs: run00002 {counts}, setup_failed"
    # No reason, or one that is not an object or has no code, adds nothing to the run.
    bare = [
        run("run00003"),
        run("run00004", failure=None, public_failure=None),
        run("run00005", public_failure="setup_failed"),
        run("run00006", public_failure=["setup_failed"]),
        run("run00007", public_failure={}),
        run("run00008", public_failure={"code": None}),
        run("run00009", failure="the agent could not be reached"),
        run("run00010", failure={"detail": "the agent could not be reached"}),
        run("run00011", failure={"code": ""}, public_failure={"code": ""}),
    ]
    assert recent_runs_line(*bare) == "- Recent runs: " + "; ".join(f"{one['run_id']} {counts}" for one in bare)


def test_the_secret_guard_refuses_env_reads_and_scrubs_the_shell():
    from fi.alk.harness.config import scrubbed_command, secret_refusal

    for tool, arguments in (
        ("Bash", {"command": "printenv"}),
        ("Bash", {"command": "echo $SOME_API_KEY"}),
        ("Bash", {"command": "cat /proc/1/environ"}),
        ("Read", {"file_path": "/work/authoring/.env"}),
        ("Read", {"file_path": "/run/futureagi/conversation.json"}),
        ("Write", {"file_path": "/work/authoring/scenarios/a/scenario.json"}),
        ("Read", {"file_path": "/work/authoring/../../run/futureagi/simulator-secrets.json"}),
        ("Read", {"file_path": "/work/.authoring-credentials/google.json"}),
        ("Grep", {"pattern": "KEY", "path": "/run"}),
        ("Grep", {"pattern": "KEY", "path": "/"}),
    ):
        assert secret_refusal(tool, arguments), (tool, arguments)
    for tool, arguments in (
        ("Bash", {"command": "ls scenarios | wc -l"}),
        ("Read", {"file_path": "/work/authoring/contract.json"}),
        ("Write", {"file_path": "/tmp/analysis.py"}),
        ("Grep", {"pattern": "refund", "path": "/work/authoring/scenarios"}),
    ):
        assert not secret_refusal(tool, arguments), (tool, arguments)
    assert scrubbed_command("ls").startswith("env -i ")


def test_world_change_is_all_or_nothing_and_reports_counts(tmp_path):
    import sqlite3

    from fi.alk.harness.builder import world_change

    db = sqlite3.connect(tmp_path / "world.sqlite")
    db.executescript(
        "PRAGMA foreign_keys=ON; CREATE TABLE a(id TEXT PRIMARY KEY);"
        "CREATE TABLE b(id TEXT, a_id TEXT REFERENCES a(id));"
        "INSERT INTO a VALUES ('x'); INSERT INTO b VALUES ('1', 'x');"
    )
    db.close()

    assert "1 rows changed" in world_change(tmp_path, "INSERT INTO a VALUES ('y')")
    assert "refused" in world_change(tmp_path, "DELETE FROM a WHERE id = 'x'")
    assert "exactly one" in world_change(tmp_path, "DROP TABLE a")
    assert "a: 2, b: 1" in world_change(tmp_path, "UPDATE b SET id = '2'")


def _meta_world(
    out: Path,
    value: str,
    schema: str = "CREATE TABLE meta (key TEXT PRIMARY KEY, value JSONB NOT NULL);\n",
) -> Path:
    """An authoring world as a repository agent leaves it: the agent's own schema types
    ``meta.value`` jsonb, the world copied it as TEXT, and no source model records tables
    (at authoring the seed-time model does not exist yet). Returns the agent's source root."""
    import sqlite3

    agent = out / "agent"
    (agent / "db").mkdir(parents=True)
    (agent / "db" / "schema.sql").write_text(schema)
    db = sqlite3.connect(out / "world.sqlite")
    db.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    db.execute("INSERT INTO meta VALUES ('session', ?)", (value,))
    db.commit()
    db.close()
    return agent


def _meta(out: Path) -> list[tuple[str, str]]:
    import sqlite3

    db = sqlite3.connect(out / "world.sqlite")
    try:
        return db.execute("SELECT key, value FROM meta ORDER BY key").fetchall()
    finally:
        db.close()


def test_change_world_refuses_bare_text_in_a_json_column_and_leaves_the_world(tmp_path):
    agent = _meta_world(tmp_path, "{}")
    server = builder.suite_server(tmp_path, [], source_root=agent)
    change = next(one for one in server.tools if one.name == "change_world")

    said = asyncio.run(
        change.handler({"sql": "UPDATE meta SET value = '2026-06-03' WHERE key = 'session'"})
    )["content"][0]["text"]

    assert said.startswith("Not changed")
    assert "meta.value" in said and '\'"2026-06-03"\'' in said
    assert _meta(tmp_path) == [("session", "{}")]


def test_world_change_keeps_json_text_in_a_json_column(tmp_path):
    from fi.alk.harness.builder import world_change

    agent = _meta_world(tmp_path, "{}")

    said = world_change(
        tmp_path,
        "INSERT INTO meta VALUES ('current_date', '\"2026-06-03\"')",
        source_root=agent,
    )

    assert "1 rows changed" in said
    assert _meta(tmp_path) == [("current_date", '"2026-06-03"'), ("session", "{}")]


def test_world_change_is_not_blocked_by_bare_text_the_world_already_held(tmp_path):
    from fi.alk.harness.builder import world_change

    agent = _meta_world(tmp_path, "already-bare")

    said = world_change(
        tmp_path, "INSERT INTO meta VALUES ('flags', '[]')", source_root=agent
    )

    assert "1 rows changed" in said


@pytest.mark.parametrize(
    "statement",
    [
        "INSERT INTO meta VALUES ('current_date', '2026-06-03')",
        # The same bare text once more is one more cell the import refuses.
        "INSERT INTO meta VALUES ('again', 'already-bare')",
    ],
)
def test_world_change_refuses_new_bare_text_in_a_column_that_already_held_some(
    tmp_path, statement
):
    from fi.alk.harness.builder import world_change

    agent = _meta_world(tmp_path, "already-bare")

    said = world_change(tmp_path, statement, source_root=agent)

    assert said.startswith("Not changed") and "meta.value" in said
    assert _meta(tmp_path) == [("session", "already-bare")]


def test_world_change_repairs_bare_text_one_cell_at_a_time(tmp_path):
    from fi.alk.harness.builder import world_change

    agent = _meta_world(tmp_path, "already-bare")
    world_change(tmp_path, "INSERT INTO meta VALUES ('other', '{}')", source_root=agent)

    said = world_change(
        tmp_path,
        "UPDATE meta SET value = '\"already-bare\"' WHERE key = 'session'",
        source_root=agent,
    )

    assert "1 rows changed" in said
    assert _meta(tmp_path) == [("other", "{}"), ("session", '"already-bare"')]


def test_world_change_refuses_bare_text_in_a_json_column_of_a_qualified_table(tmp_path):
    from fi.alk.harness.builder import world_change

    agent = _meta_world(
        tmp_path,
        "{}",
        schema='CREATE TABLE "public"."meta" (key TEXT PRIMARY KEY, '
        "value JSONB NOT NULL DEFAULT '[]'::jsonb);\n",
    )

    said = world_change(
        tmp_path, "INSERT INTO meta VALUES ('current_date', '2026-06-03')", source_root=agent
    )

    assert said.startswith("Not changed") and "meta.value" in said
    assert _meta(tmp_path) == [("session", "{}")]


def test_world_change_refuses_a_literal_json_has_no_form_for(tmp_path):
    from fi.alk.harness.builder import world_change

    agent = _meta_world(tmp_path, "{}")

    # A Python literal parses, but to a set inside a list, which JSON cannot hold.
    said = world_change(
        tmp_path, "INSERT INTO meta VALUES ('flags', '[{1, 2}]')", source_root=agent
    )

    assert said.startswith("Not changed") and "meta.value" in said
    assert _meta(tmp_path) == [("session", "{}")]


def test_meaning_changes_wait_for_a_yes_to_that_call_but_surface_edits_do_not(tmp_path, monkeypatch):
    from fi.alk.harness.backends import ToolSpec
    from fi.alk.harness.hosted_chat_entrypoint import _CONFIRM

    client = BuilderClient()
    runtime = _runtime(tmp_path, client, monkeypatch)
    (tmp_path / "scenarios" / "one" / "scenario.json").write_text(
        json.dumps(
            {
                "name": "one",
                "scenario_key": "one",
                "instruction": "ask for a refund",
                "persona": {"name": "Ana", "accent": "American"},
                "solution": [
                    {
                        "tool": "refund",
                        "arguments": {"id": "7"},
                        "environment_arguments": {},
                    }
                ],
            }
        )
    )
    (tmp_path / "sub_goals.json").write_text(
        json.dumps({"sub_goals": [{"name": "refunded", "description": "x"}]})
    )
    calls, asked, answers = [], [], []

    async def handler(args):
        calls.append(args)
        return {"content": [{"type": "text", "text": "kept"}]}

    async def ask(tool, payload, context):
        asked.append(payload["question"])
        return {"content": [{"type": "text", "text": answers.pop(0)}]}

    runtime._ask = ask
    submit = runtime._confirmed(ToolSpec("submit_scenario", "", {}, handler))
    drop = runtime._confirmed(ToolSpec("drop_scenarios", "", {}, handler))
    goal = runtime._confirmed(ToolSpec("add_sub_goal", "", {}, handler))

    surface = {"name": "one", "instruction": "ask for a refund", "persona": {"name": "Ana", "accent": "Indian"}}
    meaning = {"name": "one", "instruction": "ask for a cancellation", "persona": {"name": "Ana"}}
    assert asyncio.run(submit.handler(surface)).get("is_error") is None
    assert asyncio.run(submit.handler({"name": "two", "instruction": "anything"})).get("is_error") is None
    assert asyncio.run(goal.handler({"name": "new-goal"})).get("is_error") is None
    assert (
        asyncio.run(
            submit.handler({**surface, "name": "uno", "scenario_key": "one"})
        ).get("is_error")
        is None
    )
    (tmp_path / "scenarios" / "old").mkdir()
    (tmp_path / "scenarios" / "old" / "scenario.json").write_text(
        json.dumps({"name": "old"})
    )
    answers.append("No")
    unreadable = {"name": "old", "instruction": "anything"}
    assert asyncio.run(submit.handler(unreadable))["is_error"] is True
    asked.pop()
    resubmitted = {
        **surface,
        "name": "uno",
        "scenario_key": "one",
        "solution": [{"tool": "refund", "arguments": {"id": "7"}}],
    }
    assert asyncio.run(submit.handler(resubmitted)).get("is_error") is None
    assert asked == []
    answers.append("No")
    assert (
        asyncio.run(submit.handler({**meaning, "name": "uno", "scenario_key": "one"}))[
            "is_error"
        ]
        is True
    )
    assert "ask for a cancellation" in asked.pop()
    assert not runtime._changes_situation(
        {"scenario_key": "one", "persona": {"name": "Ana"}}
    )
    assert runtime._changes_situation({"scenario_key": "one", "persona": {"accent": "Indian"}})

    answers.extend(["No, keep it", "Which scenarios use it?"])
    assert asyncio.run(drop.handler({"names": ["one"]}))["is_error"] is True
    assert asyncio.run(submit.handler(meaning))["is_error"] is True
    answers.append(_CONFIRM)
    assert asyncio.run(goal.handler({"name": "refunded"})).get("is_error") is None
    answers.append("No")
    assert asyncio.run(drop.handler({"names": ["one"]}))["is_error"] is True
    assert "drop_scenarios" in asked[0] and "add_sub_goal" in asked[2]
    long_meaning = {**meaning, "setup_code": "def setup(world):\n" + "    pass\n" * 200 + "    world.done()"}
    answers.append("No")
    assert asyncio.run(submit.handler(long_meaning))["is_error"] is True
    assert "world.done()" in asked[-1]

    runtime._note_health("one is broken")
    answers.append("No")
    assert asyncio.run(submit.handler(meaning))["is_error"] is True
    assert asyncio.run(submit.handler(surface)).get("is_error") is None
    assert len(calls) == 7


def test_an_edit_and_a_clear_go_through_the_same_confirmation_as_a_submission(
    tmp_path, monkeypatch
):
    from fi.alk.harness.backends import ToolSpec

    runtime = _runtime(tmp_path, BuilderClient(), monkeypatch)
    (tmp_path / "scenarios" / "one" / "scenario.json").write_text(
        json.dumps(
            {
                "name": "one",
                "scenario_key": "one",
                "instruction": "ask for a refund",
                "persona": {"name": "Ana", "accent": "American"},
                "fixture": {"origin": "seed", "order": "7"},
                "solution": [
                    {
                        "tool": "refund",
                        "arguments": {"id": "7"},
                        "environment_arguments": {},
                    }
                ],
            }
        )
    )
    calls, asked, answers = [], [], []

    async def handler(args):
        calls.append(args)
        return {"content": [{"type": "text", "text": "kept"}]}

    async def ask(tool, payload, context):
        asked.append(payload["question"])
        return {"content": [{"type": "text", "text": answers.pop(0)}]}

    runtime._ask = ask
    edit = runtime._confirmed(ToolSpec("edit_scenario", "", {}, handler))
    assert (
        asyncio.run(
            edit.handler({"scenario_key": "one", "persona": {"accent": "Indian"}})
        ).get("is_error")
        is None
    )
    assert asked == []
    answers.append("No")
    assert (
        asyncio.run(edit.handler({"scenario_key": "one", "clear": ["solution"]}))[
            "is_error"
        ]
        is True
    )
    assert len(asked) == 1
    assert runtime._changes_situation({"scenario_key": "one", "clear": ["fixture"]})
    assert runtime._changes_situation({"scenario_key": "one", "clear": ["persona"]})
    assert runtime._changes_situation(
        {"scenario_key": "one", "clear": ["persona.accent"]}
    )
    runtime._from_platform = True
    assert (
        asyncio.run(edit.handler({"scenario_key": "one", "clear": ["fixture"]}))[
            "is_error"
        ]
        is True
    )
    assert len(calls) == 1


_EVERY_CHANGE = "Yes, make every change for this request"


def _guarded_refund_changes(tmp_path, monkeypatch, answer):
    """A saved scenario and sub-goal, and guarded tools whose changes to them each need a yes."""
    from fi.alk.harness.backends import ToolSpec

    runtime = _runtime(tmp_path, BuilderClient(), monkeypatch)
    (tmp_path / "scenarios" / "one" / "scenario.json").write_text(
        json.dumps({"name": "one", "scenario_key": "one", "instruction": "ask for a refund"})
    )
    (tmp_path / "sub_goals.json").write_text(
        json.dumps({"sub_goals": [{"name": "refunded", "description": "x"}]})
    )
    ran, offered = [], []

    async def handler(args):
        ran.append(args)
        return {"content": [{"type": "text", "text": "kept"}]}

    async def ask(tool, payload, context):
        offered.append(payload["options"])
        await asyncio.sleep(0.01)  # the person takes a moment to answer
        return {"content": [{"type": "text", "text": answer(len(offered))}]}

    runtime._ask = ask

    def guarded(name):
        return runtime._confirmed(ToolSpec(name, "", {}, handler)).handler

    return runtime, guarded, ran, offered


def test_one_yes_to_every_change_runs_the_rest_of_its_message_and_the_next_message_asks_again(
    tmp_path, monkeypatch
):
    from fi.alk.harness.hosted_chat_entrypoint import _CONFIRM

    answers = [_EVERY_CHANGE, "No"]
    runtime, guarded, ran, offered = _guarded_refund_changes(
        tmp_path, monkeypatch, lambda asked: answers[asked - 1]
    )
    edit, goal = guarded("edit_scenario"), guarded("add_sub_goal")
    turns = [
        [
            lambda: edit({"scenario_key": "one", "instruction": "ask for a cancellation"}),
            lambda: goal({"name": "refunded", "description": "y"}),
            lambda: edit({"scenario_key": "one", "instruction": "ask for store credit"}),
        ],
        [lambda: edit({"scenario_key": "one", "instruction": "ask for an exchange"})],
    ]
    results: list[list[dict]] = []

    class Changing(BuilderConversation):
        def __init__(self):
            super().__init__(lambda: None)

        async def say(self, message, on_event=None):
            results.append([await change() for change in turns[len(results)]])
            on_event(RuntimeEvent(kind="text", text="Done.", detail={"stage": "builder"}))

    runtime.conversation = Changing()
    runtime._mint_published()
    for sequence in (1, 2):
        command = {
            "sequence": sequence,
            "message_id": f"m-{sequence}",
            "kind": "user_message",
            "payload": {"content": "Add 30 more scenarios so it has 60 in total"},
        }
        asyncio.run(runtime._handle(command))

    # One question for the whole first message, then one again for the next.
    assert offered == [[_CONFIRM, _EVERY_CHANGE, "No"]] * 2
    assert [one.get("is_error") for one in results[0]] == [None, None, None]
    assert results[1][0]["is_error"] is True and "they said: No" in results[1][0]["content"][0]["text"]
    assert [args.get("instruction") or args["name"] for args in ran] == [
        "ask for a cancellation",
        "refunded",
        "ask for store credit",
    ]


def test_the_question_before_a_change_shows_names_as_they_are_written(tmp_path, monkeypatch):
    from fi.alk.harness.hosted_chat_entrypoint import _CONFIRM

    runtime, guarded, ran, _offered = _guarded_refund_changes(tmp_path, monkeypatch, lambda asked: _CONFIRM)
    questions = []
    asked = runtime._ask

    async def ask(tool, payload, context):
        questions.append(payload["question"])
        return await asked(tool, payload, context)

    runtime._ask = ask
    assert asyncio.run(guarded("add_actor")({"id": "zoe", "name": "Zoë Müller"})).get("is_error") is None
    assert "Zoë Müller" in questions[0] and "\\u00eb" not in questions[0]


def test_a_yes_to_one_change_runs_only_that_change_and_a_no_still_refuses(tmp_path, monkeypatch):
    from fi.alk.harness.hosted_chat_entrypoint import _CONFIRM

    answers = [_CONFIRM, "No", _CONFIRM]
    _, guarded, ran, offered = _guarded_refund_changes(
        tmp_path, monkeypatch, lambda asked: answers[asked - 1]
    )
    edit, goal = guarded("edit_scenario"), guarded("add_sub_goal")

    assert asyncio.run(edit({"scenario_key": "one", "instruction": "ask for a cancellation"})).get("is_error") is None
    refused = asyncio.run(goal({"name": "refunded", "description": "y"}))
    assert refused["is_error"] is True and "did not confirm" in refused["content"][0]["text"]
    assert asyncio.run(goal({"name": "refunded", "description": "z"})).get("is_error") is None
    assert len(offered) == 3
    assert [args.get("instruction") or args["description"] for args in ran] == ["ask for a cancellation", "z"]


def test_changes_made_at_once_ask_one_at_a_time_so_one_yes_to_every_change_runs_them_all(
    tmp_path, monkeypatch
):
    _, guarded, ran, offered = _guarded_refund_changes(
        tmp_path, monkeypatch, lambda asked: _EVERY_CHANGE
    )
    edit = guarded("edit_scenario")

    async def together():
        return await asyncio.gather(
            *(
                edit({"scenario_key": "one", "instruction": f"ask for refund number {n}"})
                for n in range(3)
            )
        )

    assert [one.get("is_error") for one in asyncio.run(together())] == [None, None, None]
    # A second open question would have no answer: the platform takes one to the latest only.
    assert len(offered) == 1 and len(ran) == 3


def test_a_drop_after_a_yes_to_every_change_still_asks_on_its_own(tmp_path, monkeypatch):
    from fi.alk.harness.hosted_chat_entrypoint import _CONFIRM

    answers = [_EVERY_CHANGE, _EVERY_CHANGE, _CONFIRM]
    _, guarded, ran, offered = _guarded_refund_changes(
        tmp_path, monkeypatch, lambda asked: answers[asked - 1]
    )
    edit, drop = guarded("edit_scenario"), guarded("drop_scenario")

    assert asyncio.run(edit({"scenario_key": "one", "instruction": "ask for a cancellation"})).get("is_error") is None
    # Not offered on a drop, so the batch answer typed in does not run it.
    assert asyncio.run(drop({"name": "one"})).get("is_error") is True
    assert asyncio.run(drop({"name": "one"})).get("is_error") is None
    assert asyncio.run(edit({"scenario_key": "one", "instruction": "ask for store credit"})).get("is_error") is None
    assert offered == [[_CONFIRM, _EVERY_CHANGE, "No"], [_CONFIRM, "No"], [_CONFIRM, "No"]]
    assert [args.get("instruction") or args["name"] for args in ran] == [
        "ask for a cancellation",
        "one",
        "ask for store credit",
    ]


def test_only_scenario_and_sub_goal_changes_are_covered_by_a_yes_to_every_change():
    from fi.alk.harness.hosted_chat_entrypoint import _ASKS_ALONE, _NEEDS_CONFIRMATION

    # A newly guarded tool fails here until it is put on one side or the other.
    assert _ASKS_ALONE < _NEEDS_CONFIRMATION
    assert _NEEDS_CONFIRMATION - _ASKS_ALONE == {"submit_scenario", "edit_scenario", "add_sub_goal"}


def test_the_keys_the_platform_has_used_are_never_given_to_a_new_scenario(
    tmp_path, monkeypatch
):
    from fi.alk.harness.scenario import used_keys

    monkeypatch.setenv("ALK_HARNESS", "vertex-gemini")
    monkeypatch.setenv("ALK_GOOGLE_ADK_EXPLICITLY_APPROVED_BY_USER", "1")
    policy = tmp_path / "policy.yaml"
    policy.write_text(
        "schema_version: 1\nharness_chat:\n  enabled: true\n", encoding="utf-8"
    )
    HostedChatRuntime(
        client=BuilderClient(),  # type: ignore[arg-type]
        policy=load_chat_policy(policy),
        workspace=tmp_path,
        source=tmp_path,
        job={
            "metadata": {"agent_name": "demo", "used_scenario_keys": ["two", "one"]},
            "scenario_count": 1,
        },
    )
    assert {"one", "two"} <= used_keys(tmp_path)


def test_the_harness_builds_from_an_empty_workspace_with_the_tools_for_what_exists(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("ALK_HARNESS", "claude")
    policy = tmp_path / "policy.yaml"
    policy.write_text(
        "schema_version: 1\nharness_chat:\n  enabled: true\n  stages:\n    builder:\n      enabled: true\n"
        "  lifecycle:\n    request_user_input: true\n",
        encoding="utf-8",
    )
    source = tmp_path / "source"
    source.mkdir()
    (source / "agent.py").write_text("def answer():\n    return 'hi'\n", encoding="utf-8")
    workspace = tmp_path / "authoring"
    workspace.mkdir()

    class LiveBuildClient(BuilderClient):
        def __init__(self):
            super().__init__()
            self.turn_context = {**self.capabilities.turn_context, "capabilities": {"control_only": True}}

        async def overview(self):
            return {}

    client = LiveBuildClient()
    runtime = HostedChatRuntime(
        client=client,  # type: ignore[arg-type]
        policy=load_chat_policy(policy),
        workspace=workspace,
        source=source,
        job={"metadata": {"agent_name": "demo"}, "scenario_count": 3},
    )
    assert isinstance(runtime.conversation, BuilderConversation)
    stage = asyncio.run(runtime._open_builder())
    granted = set(stage.spec.granted())
    assert "mcp__platform__finish_build" in granted and "mcp__knowledge__read_skill" in granted
    assert any(name.endswith("submit_contract") for name in granted)
    assert "Sub-goals are shared" in stage.spec.system_prompt or "shared sub-goals" in stage.spec.system_prompt

    finish = next(one for one in stage.spec.servers["platform"].tools if one.name == "finish_build")
    refused = asyncio.run(finish.handler({}))
    assert refused["is_error"] and "no contract is saved" in refused["content"][0]["text"]

    from fi.alk.harness import builder, scenario_tools

    monkeypatch.setattr(runtime, "_what_exists", lambda: (True, True))
    monkeypatch.setattr(scenario_tools, "load_scenarios", lambda path: ["one", "two"])
    monkeypatch.setattr(builder, "suite_health", lambda *args, **kwargs: [])
    short = asyncio.run(finish.handler({}))
    assert short["is_error"] and "2 of the 3 scenarios" in short["content"][0]["text"]
    assert not (workspace / ".futureagi-build-finished.json").exists()
    monkeypatch.setattr(scenario_tools, "load_scenarios", lambda path: ["one", "two", "three", "four"])
    over = asyncio.run(finish.handler({}))
    assert over["is_error"] and "the build asked for 3" in over["content"][0]["text"]
    assert not (workspace / ".futureagi-build-finished.json").exists()

    async def commands():
        return [{"sequence": 7, "message_id": "m7", "kind": "user_message", "payload": {"content": "add a lapsed policy"}}]

    client.commands = commands
    stopped = []

    class Working:
        async def interrupt_response(self):
            stopped.append(True)
            return True

        async def close(self):
            pass

    runtime.conversation = Working()

    async def building():
        while not stopped:
            await asyncio.sleep(0.05)

    yielded = asyncio.run(runtime._turn_until_interrupted(building(), command_sequence=1))
    assert yielded["message_id"] == "m7" and stopped
    # Answered next as its own turn, so it is not acknowledged here.
    assert runtime._turn_acknowledged_through == 0



def test_opening_a_chat_on_a_built_environment_does_not_reprove_the_whole_suite(tmp_path, monkeypatch):
    import pytest

    from fi.alk.harness import builder
    from fi.alk.harness.backends import ToolServer
    from fi.alk.harness.contract import AgentContract

    class Opened(Exception):
        pass

    def health(*args, **kwargs):
        raise Opened(kwargs)

    empty = ToolServer(name="stub", version="1", tools=[])
    monkeypatch.setattr(builder, "load_scenarios", lambda out: ["saved"])
    monkeypatch.setattr(builder, "scenario_tools", lambda *args, **kwargs: (empty, ["saved"]))
    monkeypatch.setattr(builder, "knowledge_server", lambda *args, **kwargs: empty)
    monkeypatch.setattr(builder, "suite_server", lambda *args, **kwargs: empty)
    monkeypatch.setattr(builder, "suite_health", health)
    with pytest.raises(Opened) as opened:
        builder.open_builder(AgentContract(agent_name="demo"), out=tmp_path, source_root=None)
    assert not opened.value.args[0].get("prove_all")


def _job(source_kind: str, connector: str, mode: str, config: dict) -> dict:
    return {
        "job_id": "job-1",
        "run_id": "run-1",
        "execution": "hosted",
        "source": {"kind": source_kind, "visibility": "public"}
        if source_kind == "provider"
        else {"kind": "archive", "archive_artifact_id": "source-1"},
        "agent": {
            "connector": connector,
            "mode": mode,
            "config": config,
            "secret_refs": {
                "VAPI_API_KEY": {"manager": "platform-vault", "key": "vapi-key", "purpose": "target_provider"}
            }
            if mode == "provider_import"
            else {},
        },
        "scenario_count": 1,
        "runtime": {"isolation": "dedicated_vm", "cpu_units": 2, "memory_mb": 4096, "parallelism": 1},
        "metadata": {"agent_name": "demo"},
    }


def _opened_source(tmp_path: Path, monkeypatch, job: dict):
    opened = {}
    monkeypatch.setattr(
        "fi.alk.harness.builder.open_for_building",
        lambda contract, **kwargs: opened.update(kwargs),
    )
    source = tmp_path / "source"
    source.mkdir(exist_ok=True)
    runtime = _runtime(tmp_path / "authoring", BuilderClient(), monkeypatch)
    runtime.source = source
    runtime.job = job
    runtime._open_for_building(None)
    return opened["source"]


def test_a_phone_target_opens_the_builder_on_its_supplied_prompt(tmp_path, monkeypatch):
    monkeypatch.setenv("ALK_PROVIDER_IMPORT_PROFILE_PATH", "")
    monkeypatch.delenv("ALK_PROVIDER_IMPORT_PROFILE_PATH")
    job = _job(
        "provider",
        "phone",
        "connect_only",
        {"phone_number": "+14155551234", "target_system_prompt": "Answer ride questions."},
    )

    source = _opened_source(tmp_path, monkeypatch, job)

    assert source.kind == "provider"
    assert "Answer ride questions." in source.briefing()


def test_an_imported_provider_reaches_the_builder_from_the_build_process_cache(
    tmp_path, monkeypatch
):
    import os

    from fi.alk.harness.understand import _provider_import_briefing

    monkeypatch.setenv("ALK_PROVIDER_IMPORT_PROFILE_PATH", "")
    monkeypatch.delenv("ALK_PROVIDER_IMPORT_PROFILE_PATH")
    (tmp_path / "provider-import-profile.json").write_text(
        json.dumps({"provider": "vapi", "system_prompt": "Imported assistant prompt."})
    )
    job = _job("archive", "vapi", "provider_import", {"assistant_id": "asst-1"})

    source = _opened_source(tmp_path, monkeypatch, job)

    assert source.kind == "repo"
    assert os.environ["ALK_PROVIDER_IMPORT_PROFILE_PATH"] == str(tmp_path / "provider-import-profile.json")
    assert "Imported assistant prompt." in _provider_import_briefing()


def test_a_repository_opens_the_builder_on_its_source(tmp_path, monkeypatch):
    monkeypatch.setenv("ALK_PROVIDER_IMPORT_PROFILE_PATH", "")
    monkeypatch.delenv("ALK_PROVIDER_IMPORT_PROFILE_PATH")
    job = _job("archive", "livekit", "connect_only", {})

    source = _opened_source(tmp_path, monkeypatch, job)

    assert source.kind == "repo"
    assert "ALK_PROVIDER_IMPORT_PROFILE_PATH" not in __import__("os").environ


def test_a_retried_run_start_sends_the_same_operation_id(monkeypatch):
    from types import SimpleNamespace

    body = _capabilities().model_dump(mode="json")
    body["endpoints"]["run_start"] = body["endpoints"]["run_status"].replace("run-status", "run-start")
    sent = []

    class Transport:
        def request(self, method, url, **kwargs):
            sent.append(kwargs.get("json_body"))
            return SimpleNamespace(status_code=503 if len(sent) == 1 else 200, body={"run_id": "r-1"})

    async def no_sleep(_delay):
        return None

    monkeypatch.setattr(asyncio, "sleep", no_sleep)
    client = ConversationClient(ConversationCapabilities.model_validate(body), transport=Transport())

    asyncio.run(client.start_run([1], [], 1))

    assert len(sent) == 2 and sent[0]["operation_id"] == sent[1]["operation_id"]


def test_a_sub_agent_replacing_a_shared_sub_goal_waits_for_a_yes(tmp_path, monkeypatch):
    from fi.alk.harness.backends import SessionSpec, ToolSpec, WorkerSpec, tool_server

    runtime = _runtime(tmp_path, BuilderClient(), monkeypatch)
    (tmp_path / "sub_goals.json").write_text(json.dumps({"sub_goals": [{"name": "refunded", "description": "x"}]}))
    ran, asked = [], []

    async def handler(args):
        ran.append(args)
        return {"content": [{"type": "text", "text": "kept"}]}

    async def ask(tool, payload, context):
        asked.append(tool)
        return {"content": [{"type": "text", "text": "No"}]}

    runtime._ask = ask
    server = tool_server(name="scenarios", version="1", tools=[ToolSpec("add_sub_goal", "", {}, handler)])
    spec = SessionSpec(
        system_prompt="", servers={"scenarios": server},
        workers={"scenario_writer": WorkerSpec(description="", instructions="", servers={"scenarios": server})},
    )
    runtime._guard(spec)
    replace_goal = spec.workers["scenario_writer"].servers["scenarios"].tools[0].handler

    assert asyncio.run(replace_goal({"name": "refunded"}))["is_error"] is True
    assert asyncio.run(replace_goal({"name": "a-new-goal"})).get("is_error") is None
    assert asked == ["add_sub_goal"] and ran == [{"name": "a-new-goal"}]


def test_file_tools_on_any_backend_never_return_credentials(tmp_path):
    from fi.alk.harness.backends.files import file_tools
    from fi.alk.harness.backends.vertex_gemini import _spec_tool

    work = tmp_path / "work"
    (work / "scenarios").mkdir(parents=True)
    (work / "scenarios" / "a.json").write_text("SENTINEL-free")
    (work / ".env").write_text("SENTINEL=1")
    (work / "service_account.json").write_text('{"SENTINEL": 1}')
    # The names TH-9042 added, each holding the same marker.
    added = (".pgpass", ".kube/config", ".docker/config.json", "infra/terraform.tfstate", "gcp-key.json", "id_ed25519")
    for name in added:
        (work / name).parent.mkdir(parents=True, exist_ok=True)
        (work / name).write_text("SENTINEL=2")
    tools = {spec.name: _spec_tool(spec.name, spec) for spec in file_tools(str(work / "scenarios"))}

    def run(name, **args):
        result = asyncio.run(tools[name].run_async(args=args, tool_context=None))
        return result["content"][0]["text"]

    assert "SENTINEL=1" not in run("Read", file_path="../.env")
    assert "SENTINEL" not in run("Read", file_path=str(work / "service_account.json")).replace("SENTINEL-free", "")
    found = run("Grep", pattern="SENTINEL", path="..")
    assert "SENTINEL-free" in found and "SENTINEL=1" not in found and '{"SENTINEL' not in found
    assert ".env" not in run("Glob", pattern="*", path="..")
    assert "a.json" in run("Glob", pattern="*.json")
    assert "kept out of this session" in run("Grep", pattern="x", path="/")
    assert "SENTINEL=2" not in run("Grep", pattern="SENTINEL", path="..")
    for name in added:
        assert "SENTINEL=2" not in run("Read", file_path=f"../{name}"), name
        assert name.rsplit("/", 1)[-1] not in run("Glob", pattern="**/*", path=".."), name


def test_the_gate_judges_a_call_where_the_session_resolves_it(tmp_path):
    """Through the hook itself, with the payload's cwd: a relative path resolves in the session's
    folder, not the harness's (TH-9042)."""
    from fi.alk.harness.config import gate_hooks

    session = tmp_path / "session"
    (session / "k").mkdir(parents=True)
    (session / ".pgpass").write_text("x")
    (session / "notes.txt").symlink_to(".pgpass")
    refuse = gate_hooks(["Read", "Glob", "Grep"])["PreToolUse"][0].hooks[0]

    def denied(tool, arguments, cwd=str(session)):
        payload = {"tool_name": tool, "tool_input": arguments, "cwd": cwd}
        answer = asyncio.run(refuse(payload, None, None))
        return answer.get("hookSpecificOutput", {}).get("permissionDecision") == "deny"

    assert denied("Grep", {"pattern": "x", "path": "notes.txt"})
    assert denied("Read", {"file_path": "notes.txt"})
    assert denied("Grep", {"pattern": "x", "path": "."}, cwd="/run")
    assert denied("Glob", {"pattern": "**/.kube/config"})
    assert denied("Glob", {"pattern": "**/*.tfstate"})
    for name in (".pgpass", ".kube/config", ".docker/config.json", "x.tfstate", "gcp-key.json", "id_ecdsa_sk"):
        assert denied("Read", {"file_path": str(session / name)}), name
    assert not denied("Read", {"file_path": str(session / ".kube" / "configmap.yaml")})
    assert not denied("Grep", {"pattern": "x", "path": "k"})
    assert not denied("Grep", {"pattern": "x", "path": "notes.txt"}, cwd=str(tmp_path))


class RebuildClient(BuilderClient):
    def __init__(self, workspace: Path):
        super().__init__()
        self.workspace = workspace
        self.results: list[dict | None] = []

    async def overview(self):
        return {}

    async def checkpoint(self, workspace):
        from fi.alk.harness.nudge import NUDGE_RESULT

        path = self.workspace / NUDGE_RESULT
        self.results.append(json.loads(path.read_text()) if path.is_file() else None)
        return await super().checkpoint(workspace)


class RebuildConversation(BuilderConversation):
    """A builder whose model turn is ``act``, run against the stage the runtime opens."""

    def __init__(self, runtime: HostedChatRuntime, act):
        super().__init__(runtime._open_builder)
        self.act = act
        self.messages: list[str] = []

    async def say(self, message, on_event=None):
        self.messages.append(message)
        self.stage = await self._open_stage(resume=True)
        self.stage.emit_event = on_event
        await self.act(self.stage)
        on_event(
            RuntimeEvent(kind="text", text="Updated.", detail={"stage": "builder"})
        )

    async def resume(self, invocation_id, on_event=None):
        await self.say("", on_event)


def _rebuild(
    tmp_path: Path,
    monkeypatch,
    stage: str,
    act,
    *,
    stale_result: bool = False,
    draft_keys: tuple[str, ...] = (),
    journal: dict | None = None,
    redeliver: bool = False,
    resumed: bool = False,
):
    from test_nudge_turn import _suite

    from fi.alk.harness import spend

    monkeypatch.setenv("ALK_HARNESS", "vertex-gemini" if resumed else "claude")
    monkeypatch.setenv("ALK_GOOGLE_ADK_EXPLICITLY_APPROVED_BY_USER", "1")
    monkeypatch.setattr(spend, "_stages", {})
    workspace = tmp_path / "work"
    workspace.mkdir()
    _suite(workspace, "adds-a-big-mac")
    if stale_result:
        from fi.alk.harness.nudge import NUDGE_RESULT

        (workspace / NUDGE_RESULT).write_text('{"nudge_id": "an-older-turn"}')
    if journal is not None:
        (workspace / ".futureagi-conversation.json").write_text(json.dumps(journal))
    policy = tmp_path / "policy.yaml"
    policy.write_text(
        "schema_version: 1\nharness_chat:\n  enabled: true\n  stages:\n    builder:\n"
        "      enabled: true\n",
        encoding="utf-8",
    )
    client = RebuildClient(workspace)
    if resumed:
        client.turn_context = {**client.turn_context, "active_invocation_id": "inv-1"}
        # The checkpoint brought the session database back, so the cut-off invocation can resume.
        (workspace / ".futureagi-adk.db").write_bytes(b"")
    runtime = HostedChatRuntime(
        client=client,  # type: ignore[arg-type]
        policy=load_chat_policy(policy),
        workspace=workspace,
        source=tmp_path / "source",
        job={"metadata": {"agent_name": "cart"}, "scenario_count": 1},
    )
    asked: list[str] = []

    async def ask(tool, payload, context):
        asked.append(tool)
        return {"content": [{"type": "text", "text": "No"}]}

    runtime._ask = ask
    conversation = RebuildConversation(runtime, act)
    runtime.conversation = conversation
    command = {
        "sequence": 3,
        "message_id": "m-3",
        "kind": "nudge",
        "payload": {
            "content": "The agent moved to v2: add was renamed.",
            "nudge_id": "n-1",
            "stage": stage,
            "user_draft_keys": list(draft_keys),
        },
    }
    asyncio.run(runtime._handle(command))
    if redeliver:
        # The turn_completed was lost: the same command reaches the restored workspace.
        client.redelivered_at = len(client.events)
        asyncio.run(runtime._handle(command))
    return runtime, client, conversation, asked


def _tool(stage, server: str, name: str):
    return next(one for one in stage.spec.servers[server].tools if one.name == name)


def _called(stage, name: str) -> None:
    stage.emit_event(
        RuntimeEvent(kind="tool", tool=f"mcp__x__{name}", detail={"call_id": name})
    )


def test_an_environment_rebuild_turn_runs_its_own_tools_and_ends_the_sandbox(
    tmp_path, monkeypatch
):
    from fi.alk.harness import spend
    from fi.alk.harness.catalogue import load_catalogue
    from fi.alk.harness.nudge import NUDGE_RESULT
    from fi.alk.harness.source_data_invariants import ARTIFACT

    seen: dict = {}

    async def act(stage):
        seen["result_at_start"] = (tmp_path / "work" / NUDGE_RESULT).exists()
        seen["granted"] = set(stage.spec.granted())
        seen["workers"] = dict(stage.spec.workers)
        seen["rule"] = await _tool(stage, "scenarios", "add_rule").handler(
            {"rule": "Always read the item back.", "why": "v2 says so in agent.py"}
        )
        await _tool(stage, "nudge", "retire_sub_goal").handler(
            {"name": "right-item", "why": "gone in v2"}
        )
        seen["added"] = await _tool(stage, "world", "add_sub_goal").handler(
            {
                "name": "cart-exists",
                "what": "the cart table is still there",
                "check": "def check(world, calls):\n    return None if 'cart' in world.state() else 'no cart'\n",
            }
        )
        seen["added_too"] = await _tool(stage, "scenarios", "add_sub_goal").handler(
            {
                "name": "one-row",
                "what": "the cart holds at most one row",
                "check": "def check(world, calls):\n    return None if len(world.state()['cart']) <= 1 else 'more'\n",
            }
        )
        spend.record(
            "builder", 0.25, turns=1, models={"m2"}, tokens_in=40, tokens_out=6
        )
        (tmp_path / "source").mkdir()
        (tmp_path / "source" / "agent.py").write_text("def add_item(item_id):\n")
        review = {
            "name": "items-exist",
            "evidence": [{"path": "agent.py", "quote": "def add("}],
        }
        (tmp_path / "work" / ARTIFACT).write_text(json.dumps({"checks": [review]}))
        await _tool(stage, "nudge", "report_update").handler(
            {"changed": True, "notes": "rule added"}
        )

    runtime, client, conversation, asked = _rebuild(
        tmp_path, monkeypatch, "environment", act, stale_result=True
    )

    granted = seen["granted"]
    assert seen["result_at_start"] is False
    assert {
        "mcp__nudge__report_update",
        "mcp__nudge__retire_sub_goal",
        "mcp__world__save_world",
    } <= granted
    assert (
        not {
            "mcp__scenarios__submit_scenario",
            "mcp__platform__save_changes",
            "Delegate",
        }
        & granted
    )
    # One world writer: change_world would bypass the world save_world keeps.
    assert not any(name.endswith("__change_world") for name in granted)
    assert seen["workers"] == {}
    # No confirmation in a rebuild turn: nobody is there to answer.
    assert asked == [] and not seen["rule"].get("is_error"), seen["rule"]
    assert not seen["added"].get("is_error"), seen["added"]
    assert not seen["added_too"].get("is_error"), seen["added_too"]
    assert load_catalogue(tmp_path / "work").names() == {
        "item-added",
        "cart-exists",
        "one-row",
    }
    assert "add was renamed" in conversation.messages[0]
    assert "builder/agent-update" in conversation.messages[0]

    kinds = [one["kind"] for one in client.events]
    committed = kinds.index("checkpoint_committed")
    completed = client.events[-1]
    assert kinds[-1] == "turn_completed" and committed < len(kinds) - 1
    assert client.events[committed]["invocation_id"] == completed["invocation_id"]
    result = client.results[-1]
    assert result["nudge_id"] == "n-1" and result["checks"]["passed"]
    # The agent's source at /work/source is what the stale-review warning reads.
    assert "items-exist" in result["checks"]["warnings"][0]
    assert client.published, "the turn's changes are published before turn_completed"
    assert completed["payload"]["outcome"] == "success"
    assert completed["payload"]["usage"] == {
        "tokens_in": 40,
        "tokens_out": 6,
        "tokens_cached": 0,
        "usd": 0.25,
        "unpriced_turns": 0,
        "models": ["m2"],
    }
    assert runtime.stopping.is_set()


def test_a_suite_rebuild_turn_cannot_amend_the_contract_or_rename(
    tmp_path, monkeypatch
):
    from test_nudge_turn import _scenario

    from fi.alk.harness.proofs import PROOFS, load_proofs

    seen: dict = {}

    async def act(stage):
        seen["granted"] = set(stage.spec.granted())
        (tmp_path / "work" / PROOFS).unlink(missing_ok=True)
        seen["renamed"] = await _tool(stage, "scenarios", "submit_scenario").handler(
            _scenario("orders-a-big-mac", scenario_key="adds-a-big-mac")
        )
        await _tool(stage, "nudge", "report_update").handler(
            {"changed": False, "notes": "fits"}
        )

    runtime, client, _conversation, asked = _rebuild(
        tmp_path, monkeypatch, "suite", act
    )

    granted = seen["granted"]
    assert {"mcp__scenarios__submit_scenario", "mcp__suite__prove_scenarios"} <= granted
    assert not {"mcp__scenarios__amend_contract", "mcp__world__save_world"} & granted
    assert (
        seen["renamed"]["is_error"]
        and "rename" in seen["renamed"]["content"][0]["text"]
    )
    assert load_proofs(tmp_path / "work")["adds-a-big-mac"]["holds"] is True
    assert client.results[-1]["stage"] == "suite" and asked == []
    assert client.events[-1]["payload"]["usage"]["tokens_in"] == 0
    assert runtime.stopping.is_set()


def test_a_failed_rebuild_turn_still_reports_usage_and_ends_the_sandbox(
    tmp_path, monkeypatch
):
    from fi.alk.harness import spend

    async def act(stage):
        spend.record("builder", 0.1, turns=1, models={"m2"}, tokens_in=5)
        raise RuntimeError("model unavailable")

    runtime, client, _conversation, _asked = _rebuild(
        tmp_path, monkeypatch, "environment", act
    )

    completed = client.events[-1]
    assert (
        completed["kind"] == "turn_completed"
        and completed["payload"]["outcome"] == "failed"
    )
    assert completed["payload"]["usage"]["tokens_in"] == 5
    assert runtime.stopping.is_set()


class SpendingConversation(EditingConversation):
    """A builder whose one turn costs what its model call reports."""

    async def say(self, message, on_event=None):
        from fi.alk.harness import spend

        spend.record("builder", 0.02, turns=1, models={"m2"}, tokens_in=40, tokens_out=6)
        await super().say(message, on_event)


def test_a_chat_turn_reports_what_it_spent_and_keeps_the_sandbox(tmp_path, monkeypatch):
    from fi.alk.harness import spend

    monkeypatch.setattr(spend, "_stages", {})
    # Spent before this turn: an earlier turn's, which it must not report again.
    spend.record("builder", 0.5, turns=1, models={"m1"}, tokens_in=100, tokens_out=10)
    client = BuilderClient()
    runtime = _runtime(tmp_path, client, monkeypatch)
    runtime.conversation = SpendingConversation(tmp_path, writes=False)

    _turn(runtime, {"content": "hello"})

    completed = client.events[-1]
    assert completed["kind"] == "turn_completed"
    # The platform meters a turn no build's ledger covers from what its ending reports.
    assert completed["payload"]["usage"] == {
        "tokens_in": 40,
        "tokens_out": 6,
        "tokens_cached": 0,
        "usd": 0.02,
        "unpriced_turns": 0,
        # Only the model this turn called, not the earlier turn's m1.
        "models": ["m2"],
    }
    assert not runtime.stopping.is_set()


class LosingClient(BuilderClient):
    """A client whose turn_completed POST fails once, as a lost delivery would."""

    def __init__(self, *, control_only: bool = False):
        super().__init__()
        self.lost = False
        self.sessions: dict[str, list] = {}
        if control_only:
            self.turn_context = {**self.turn_context, "capabilities": {"control_only": True}}

    async def emit(self, kind, **kwargs):
        if kind == "turn_completed" and not self.lost:
            self.lost = True
            raise ConversationTransportError("delivery failed")
        return await super().emit(kind, **kwargs)

    async def append_session(self, key, entries):
        self.sessions.setdefault(key["project_key"], []).extend(entries)

    async def load_session(self, key):
        return {"entries": self.sessions.get(key["project_key"], [])}


def _lose_then_replay(
    tmp_path, monkeypatch, client, restart_path, conversation=None
):
    from fi.alk.harness import spend

    monkeypatch.setattr(spend, "_stages", {})
    runtime = _runtime(tmp_path, client, monkeypatch)
    runtime.conversation = (conversation or SpendingConversation)(
        tmp_path, writes=False
    )
    with pytest.raises(ConversationTransportError):
        _turn(runtime, {"content": "hello"})
    # The restart: a new process with an empty spend ledger, the same command redelivered.
    monkeypatch.setattr(spend, "_stages", {})
    client.events.clear()
    restarted = _runtime(restart_path, client, monkeypatch)
    restarted.conversation = SpendingConversation(restart_path, writes=False)
    if restart_path != tmp_path:
        asyncio.run(restarted._restore_coordinator_state())
    _turn(restarted, {"content": "hello"})
    return [event for event in client.events if event["kind"] == "turn_completed"]


@pytest.mark.parametrize(
    ("kind", "outcome", "local_marker", "legacy", "terminal"),
    [
        ("user_message", "failed", "completed", True, "completed"),
        ("nudge", "interrupted", "ended", False, "ended"),
        ("user_message", "interrupted", "retried", False, "completed"),
        ("nudge", "failed", "retried", True, "ended"),
        ("nudge", "success", "retried", False, "completed"),
    ],
)
def test_restart_pairs_local_undelivered_ending_with_terminal_marker(
    tmp_path, monkeypatch, kind, outcome, local_marker, legacy, terminal
):
    client = LosingClient(control_only=True)
    client.lost = True  # Redelivery succeeds.
    journal, aggregate = ".futureagi-conversation.json", ".futureagi-turn-endings.json"
    entries = client.sessions["futureagi-coordinator-state"] = [
        {"files": {journal: {"turn": "retried", "remote": "completed"}}}
    ]
    runtime = _runtime(tmp_path, client, monkeypatch)
    monkeypatch.setattr(runtime, "_turn_usage", lambda: {"usage": {"tokens_in": 13}})
    ending = runtime._end_turn("turn", outcome)
    if legacy:
        next(tmp_path.glob(".futureagi-turn-ending-*.json")).unlink()
        (tmp_path / aggregate).write_text(json.dumps({"turn": ending}))
    runtime._write_journal({"turn": local_marker, "unrelated": "completed"})

    restarted = _runtime(tmp_path, client, monkeypatch)
    asyncio.run(restarted._restore_coordinator_state())
    if local_marker in {"completed", "ended"}:
        assert restarted._read_journal()["turn"] == local_marker

    emit = client.emit

    async def check_before_ack(kind, **kwargs):
        if kind == "turn_completed":
            assert entries[-1]["files"].get(aggregate) == {"turn": ending}
            assert entries[-1]["files"][journal]["turn"] == terminal
        return await emit(kind, **kwargs)

    monkeypatch.setattr(client, "emit", check_before_ack)
    asyncio.run(
        restarted._handle(
            {"sequence": 1, "message_id": "turn", "kind": kind, "payload": {}}
        )
    )
    assert restarted._read_journal() == {"turn": terminal, "remote": "completed"}
    expected = {**ending, "replayed": True} if terminal == "completed" else ending
    assert client.events[-1]["payload"] == expected
    assert not any(e["kind"] == "turn_interrupted" for e in client.events)
    assert any(e["kind"] == "checkpoint_committed" for e in client.events) == (
        kind == "nudge" and terminal == "completed"
    )
    assert len(entries) == 2
    if kind == "user_message":
        asyncio.run(
            restarted._handle(
                {"sequence": 1, "message_id": "turn", "kind": kind, "payload": {}}
            )
        )
        assert len(entries) == 2  # Already stored: no second append.


def test_workspace_replays_control_shard_without_terminal_marker(tmp_path, monkeypatch):
    control = _runtime(tmp_path, LosingClient(control_only=True), monkeypatch)
    control._write_journal({"turn": "retried"})
    monkeypatch.setattr(control, "_turn_usage", lambda: {"usage": {"tokens_in": 13}})
    ending = control._end_turn("turn", "success")

    client = BuilderClient()
    workspace = _runtime(tmp_path, client, monkeypatch)
    asyncio.run(
        workspace._handle(
            {"sequence": 1, "message_id": "turn", "kind": "user_message", "payload": {}}
        )
    )
    assert client.events[-1]["payload"] == {**ending, "replayed": True}
    assert workspace._read_journal()["turn"] == "completed"


def test_a_turn_whose_ending_was_lost_replays_its_usage_after_a_restart(
    tmp_path, monkeypatch
):
    completed = _lose_then_replay(tmp_path, monkeypatch, LosingClient(), tmp_path)

    # The same ending, usage included, marked replayed; the platform dedupes by command id.
    assert len(completed) == 1
    assert completed[0]["payload"] == {
        "command_message_id": "m-1",
        "outcome": "success",
        "usage": {
            "tokens_in": 40,
            "tokens_out": 6,
            "tokens_cached": 0,
            "usd": 0.02,
            "unpriced_turns": 0,
            "models": ["m2"],
        },
        "replayed": True,
    }


def test_a_chat_sandbox_of_its_own_keeps_the_lost_ending_across_a_restart(
    tmp_path, monkeypatch
):
    # A control-only sandbox restarts empty: the ending comes back with its coordinator state.
    fresh = tmp_path / "restarted"
    fresh.mkdir()
    completed = _lose_then_replay(
        tmp_path, monkeypatch, LosingClient(control_only=True), fresh
    )

    assert len(completed) == 1
    assert completed[0]["payload"]["replayed"] is True
    assert completed[0]["payload"]["usage"]["tokens_in"] == 40


class FailingConversation(SpendingConversation):
    """A builder whose turn spends, then fails."""

    async def say(self, message, on_event=None):
        from fi.alk.harness import spend

        spend.record("builder", 0.02, turns=1, models={"m2"}, tokens_in=40, tokens_out=6)
        raise RuntimeError("model unavailable")


@pytest.mark.parametrize("outcome", ["failed", "interrupted"])
def test_a_lost_failed_or_interrupted_ending_comes_back_in_a_fresh_sandbox(
    tmp_path, monkeypatch, outcome
):
    """What a turn that did not succeed spent is billed too, so its ending must survive."""
    conversation = FailingConversation if outcome == "failed" else None
    if outcome == "interrupted":

        async def interrupted(self, turn, *, command_sequence):
            await turn
            return {"kind": "interrupt", "message_id": "m-9", "sequence": 9}

        monkeypatch.setattr(HostedChatRuntime, "_turn_until_interrupted", interrupted)
    fresh = tmp_path / "restarted"
    fresh.mkdir()

    completed = _lose_then_replay(
        tmp_path,
        monkeypatch,
        LosingClient(control_only=True),
        fresh,
        conversation=conversation,
    )

    assert len(completed) == 1
    payload = completed[0]["payload"]
    assert payload["replayed"] is True
    assert payload["outcome"] == outcome
    assert payload["usage"]["tokens_in"] == 40
    assert payload["usage"]["usd"] == 0.02


@pytest.mark.parametrize("operation", ["replay", "checkpoint", "save", "rerun"])
def test_workspace_mode_restores_control_shards_before_archiving(
    tmp_path, monkeypatch, operation
):
    name = ".futureagi-turn-endings.json"
    old = {"command_message_id": "old", "outcome": "success"}
    (tmp_path / name).write_text(
        json.dumps({"old": old, "retry": {**old, "command_message_id": "retry"}})
    )
    control = _runtime(tmp_path, LosingClient(control_only=True), monkeypatch)
    ending = control._end_turn("retry", "interrupted")
    expected = {"old": old, "retry": ending}

    client = BuilderClient()
    workspace = _runtime(tmp_path, client, monkeypatch)
    if operation == "replay":
        assert workspace._turn_ending("retry") == ending
        return

    async def archive(root):
        assert sorted(p.name for p in root.glob(".futureagi-turn-ending*.json")) == [
            name
        ]
        assert json.loads((root / name).read_text()) == expected
        return {"digest": "synthetic", "state": "running", "stage": "builder"}

    monkeypatch.setattr(client, "checkpoint", archive)
    if operation == "checkpoint":
        asyncio.run(workspace._checkpoint())
    elif operation == "save":
        monkeypatch.setattr(
            "fi.alk.harness.bundle_author_v2.reseal_scenarios", lambda root: None
        )
        assert asyncio.run(workspace._save_changes(force=True))["applied"]
    else:
        monkeypatch.setattr(client, "rerun", archive, raising=False)
        asyncio.run(workspace._run_platform_simulation({}))


def test_workspace_checkpoint_retries_unread_ending_shard(tmp_path, monkeypatch):
    control = _runtime(tmp_path, LosingClient(control_only=True), monkeypatch)
    ending = control._end_turn("retry", "interrupted")
    (shard,) = tmp_path.glob(".futureagi-turn-ending-*.json")
    original = shard.read_bytes()
    client = BuilderClient()
    workspace = _runtime(tmp_path, client, monkeypatch)
    read_text = Path.read_text

    def fail_shard_read(path, *args, **kwargs):
        if path == shard:
            raise OSError("transient shard read failure")
        return read_text(path, *args, **kwargs)

    archived = []

    async def archive(root):
        archived.append(json.loads((root / ".futureagi-turn-endings.json").read_text()))
        return {}

    monkeypatch.setattr(client, "checkpoint", archive)
    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_text", fail_shard_read)
        with pytest.raises(OSError, match="transient shard read failure"):
            asyncio.run(workspace._checkpoint())
    assert shard.read_bytes() == original
    assert not archived

    asyncio.run(workspace._checkpoint())
    assert archived == [{"retry": ending}]
    assert not shard.exists()


def test_workspace_checkpoint_archives_one_ending_file_and_replays_turns(tmp_path, monkeypatch):
    import io
    import tarfile

    from fi.alk.harness import spend
    from fi.alk.harness.hosted_conversation import _workspace_archive

    monkeypatch.setattr(spend, "_stages", {})
    client = BuilderClient()
    workspace = tmp_path / "original"
    runtime = _runtime(workspace, client, monkeypatch)
    runtime.conversation = SpendingConversation(workspace, writes=False)
    commands = [
        {"sequence": n, "message_id": f"m-{n}", "kind": "user_message", "payload": {"content": "hello"}}
        for n in range(1, 4)
    ]
    for command in commands:
        asyncio.run(runtime._handle(command))
    expected = [event["payload"] for event in client.events if event["kind"] == "turn_completed"]
    assert len(expected) == len(commands)

    async def archive_checkpoint(workspace):
        return {"archive": _workspace_archive(workspace)}

    monkeypatch.setattr(client, "checkpoint", archive_checkpoint)
    packed = asyncio.run(runtime._checkpoint())["archive"]
    fresh = tmp_path / "restored"
    with tarfile.open(fileobj=io.BytesIO(packed), mode="r:gz") as archive:
        assert [n for n in archive.getnames() if n.startswith(".futureagi-turn-ending")] == [
            ".futureagi-turn-endings.json"
        ]
        archive.extractall(fresh, filter="data")

    restarted = _runtime(fresh, client, monkeypatch)
    client.events.clear()
    for command in commands:
        asyncio.run(restarted._handle(command))
    replay = [event["payload"] for event in client.events if event["kind"] == "turn_completed"]
    assert replay == [{**ending, "replayed": True} for ending in expected]


def test_a_control_only_checkpoint_stores_each_ending_once(tmp_path, monkeypatch):
    """The coordinator state is appended every turn: it must not carry the whole history."""
    from fi.alk.harness import spend

    monkeypatch.setattr(spend, "_stages", {})
    client = LosingClient(control_only=True)
    client.lost = True  # every delivery succeeds
    runtime = _runtime(tmp_path, client, monkeypatch)
    runtime.conversation = SpendingConversation(tmp_path, writes=False)
    turns = [f"m-{n}" for n in range(1, 6)]
    for sequence, message_id in enumerate(turns, start=1):
        command = {
            "sequence": sequence,
            "message_id": message_id,
            "kind": "user_message",
            "payload": {"content": f"turn {sequence}"},
        }
        asyncio.run(runtime._handle(command))

    entries = client.sessions["futureagi-coordinator-state"]
    stored = [
        list((entry["files"].get(".futureagi-turn-endings.json") or {}))
        for entry in entries
    ]
    assert sorted(key for keys in stored for key in keys) == turns
    assert max(len(keys) for keys in stored) == 1

    # A fresh sandbox still gets every ending back.
    fresh = tmp_path / "restarted"
    fresh.mkdir()
    restored = _runtime(fresh, client, monkeypatch)
    asyncio.run(restored._restore_coordinator_state())
    endings = json.loads((fresh / ".futureagi-turn-endings.json").read_text())
    assert sorted(endings) == turns

    # A turn after the restore adds only its own ending, not the restored ones again.
    before = len(client.sessions["futureagi-coordinator-state"])
    restored.conversation = SpendingConversation(fresh, writes=False)
    asyncio.run(
        restored._handle(
            {
                "sequence": 6,
                "message_id": "m-6",
                "kind": "user_message",
                "payload": {"content": "turn 6"},
            }
        )
    )
    added = [
        key
        for entry in client.sessions["futureagi-coordinator-state"][before:]
        for key in entry["files"].get(".futureagi-turn-endings.json") or {}
    ]
    assert added == ["m-6"]


def test_restored_checkpoint_only_processes_changed_endings(tmp_path, monkeypatch):
    client = LosingClient(control_only=True)
    name = ".futureagi-turn-endings.json"
    history = {f"old-{i}": {"command_message_id": f"old-{i}", "outcome": "failed"}
               for i in range(1000)}
    entries = client.sessions["futureagi-coordinator-state"] = [{"files": {name: history}}]
    runtime = _runtime(tmp_path, client, monkeypatch)
    asyncio.run(runtime._restore_coordinator_state())
    assert runtime._turn_ending("old-999") == history["old-999"]

    read, write, dumps = Path.read_text, Path.write_text, json.dumps
    reads, writes, historical_encodes = [], [], []

    def record_read(path, *args, **kwargs):
        if "turn-ending" in path.name:
            reads.append(path)
        return read(path, *args, **kwargs)

    def record_write(path, text, *args, **kwargs):
        if "turn-ending" in path.name:
            writes.append(len(text.encode()))
        return write(path, text, *args, **kwargs)

    def record_encode(value, *args, **kwargs):
        text = dumps(value, *args, **kwargs)
        if '"old-' in text:
            historical_encodes.append(len(text))
        return text

    monkeypatch.setattr(Path, "read_text", record_read)
    monkeypatch.setattr(Path, "write_text", record_write)
    monkeypatch.setattr(json, "dumps", record_encode)
    asyncio.run(runtime._checkpoint())
    assert name not in entries[-1]["files"]
    assert (len(reads), len(historical_encodes), sum(writes)) == (0, 0, 0)
    ending = runtime._end_turn("new", "interrupted")
    asyncio.run(runtime._checkpoint())
    assert entries[-1]["files"][name] == {"new": ending}
    assert not reads and not historical_encodes
    assert 0 < sum(writes) < 1024


def test_checkpoint_retries_only_a_locally_persisted_ending(tmp_path, monkeypatch):
    client = LosingClient(control_only=True)
    runtime = _runtime(tmp_path, client, monkeypatch)
    with monkeypatch.context() as patch:
        def fail_replace(*args):
            raise OSError("disk full")

        patch.setattr(Path, "replace", fail_replace)
        with pytest.raises(OSError, match="disk full"):
            runtime._end_turn("new", "failed")
    name = ".futureagi-turn-endings.json"
    asyncio.run(runtime._checkpoint())
    entries = client.sessions["futureagi-coordinator-state"]
    assert name not in entries[-1]["files"]
    ending = runtime._end_turn("new", "failed")
    with monkeypatch.context() as patch:
        async def fail_append(*args):
            raise ConversationTransportError("not acknowledged")

        patch.setattr(client, "append_session", fail_append)
        with pytest.raises(ConversationTransportError, match="not acknowledged"):
            asyncio.run(runtime._checkpoint())
    asyncio.run(runtime._checkpoint())
    assert entries[-1]["files"][name] == {"new": ending}
    asyncio.run(runtime._checkpoint())
    assert name not in entries[-1]["files"]


def test_reused_workspace_reuploads_only_shards_without_coordinator_endings(
    tmp_path, monkeypatch
):
    client = LosingClient(control_only=True)
    runtime = _runtime(tmp_path, client, monkeypatch)
    stale = runtime._end_turn("recorded", "failed")
    pending = runtime._end_turn("pending", "interrupted")
    authoritative = {**stale, "outcome": "success", "usage": {"tokens_in": 23}}
    name = ".futureagi-turn-endings.json"
    entries = client.sessions["futureagi-coordinator-state"] = [
        {"files": {name: {"recorded": stale}}},
        {"files": {name: {"recorded": authoritative}}},
    ]

    restarted = _runtime(tmp_path, client, monkeypatch)
    asyncio.run(restarted._restore_coordinator_state())
    assert restarted._turn_ending("recorded") == authoritative
    assert restarted._turn_ending("pending") == pending
    asyncio.run(restarted._checkpoint())
    assert entries[-1]["files"][name] == {"pending": pending}
    asyncio.run(restarted._checkpoint())
    assert name not in entries[-1]["files"]


def test_control_only_compacts_acknowledged_endings_in_batches(tmp_path, monkeypatch):
    client = LosingClient(control_only=True)
    runtime = _runtime(tmp_path, client, monkeypatch)
    aggregate = ".futureagi-turn-endings.json"
    loose = ".futureagi-turn-ending-*.json"
    snapshot_sizes = []
    write = runtime._write_dotfile

    def record_write(name, body):
        if name == aggregate:
            snapshot_sizes.append(len(body))
        write(name, body)

    monkeypatch.setattr(runtime, "_write_dotfile", record_write)
    expected = {}
    tokens = iter(range(1024))
    monkeypatch.setattr(
        runtime, "_turn_usage", lambda: {"usage": {"tokens_in": next(tokens)}}
    )
    for i in range(1024):
        key = f"turn/{i}"
        expected[key] = runtime._end_turn(
            key, ("failed", "success", "interrupted")[i % 3]
        )
        asyncio.run(runtime._checkpoint())

    assert len(list(tmp_path.glob(loose))) < len(expected) // 4
    # Count records encoded, not just snapshot writes: fixed-size intervals would
    # still serialize a quadratically growing number of historical records.
    assert 0 < sum(snapshot_sizes) < 12 * len(expected)
    for _ in range(2):
        restarted = _runtime(tmp_path, client, monkeypatch)
        assert restarted._read_turn_endings() == expected


def test_control_only_compaction_preserves_inflight_replacement(tmp_path, monkeypatch):
    client = LosingClient(control_only=True)
    runtime = _runtime(tmp_path, client, monkeypatch)
    for i in range(64):
        runtime._end_turn(str(i), "success")
    runtime._end_turn("inflight", "failed")
    append = client.append_session

    async def interrupted_append(*args):
        await append(*args)
        runtime._end_turn("inflight", "interrupted")
        runtime._end_turn("new", "success")

    with monkeypatch.context() as patch:
        patch.setattr(client, "append_session", interrupted_append)
        asyncio.run(runtime._checkpoint())
    restarted = _runtime(tmp_path, client, monkeypatch)
    asyncio.run(restarted._restore_coordinator_state())
    assert restarted._turn_ending("inflight")["outcome"] == "interrupted"
    asyncio.run(restarted._checkpoint())
    added = client.sessions["futureagi-coordinator-state"][-1]["files"][
        ".futureagi-turn-endings.json"
    ]
    assert restarted._turn_ending("new")["outcome"] == "success"
    assert added == {key: restarted._turn_ending(key) for key in ("inflight", "new")}
    assert len(list(tmp_path.glob(".futureagi-turn-ending-*.json"))) < 64


@pytest.mark.parametrize("legacy", [False, True])
def test_interrupted_restore_workspace_replay_keeps_remote_ending(
    tmp_path, monkeypatch, legacy
):
    client = LosingClient(control_only=True)
    runtime = _runtime(tmp_path, client, monkeypatch)
    first = runtime._end_turn("retry", "failed")
    asyncio.run(runtime._checkpoint())
    stale = runtime._end_turn("retry", "interrupted")
    if legacy:
        (shard,) = tmp_path.glob(".futureagi-turn-ending-*.json")
        shard.write_text(json.dumps({"retry": stale}))
    remote = {**first, "outcome": "success", "usage": {"tokens_in": 23}}
    name = ".futureagi-turn-endings.json"
    client.sessions["futureagi-coordinator-state"].append(
        {
            "files": {
                name: {"retry": remote},
                ".futureagi-conversation.json": {"retry": "completed"},
            }
        }
    )
    restarted = _runtime(tmp_path, client, monkeypatch)
    write = restarted._write_dotfile

    def stop_after_replace(filename, body):
        write(filename, body)
        if filename == name:
            raise OSError("stopped after replace")

    monkeypatch.setattr(restarted, "_write_dotfile", stop_after_replace)
    with pytest.raises(OSError, match="stopped after replace"):
        asyncio.run(restarted._restore_coordinator_state())
    replay = BuilderClient()
    workspace = _runtime(tmp_path, replay, monkeypatch)
    asyncio.run(
        workspace._handle(
            {
                "sequence": 1,
                "message_id": "retry",
                "kind": "user_message",
                "payload": {"content": "hello"},
            }
        )
    )
    assert [
        event["payload"] for event in replay.events if event["kind"] == "turn_completed"
    ] == [
        {**remote, "replayed": True},
    ]


def test_an_endings_file_that_is_not_an_object_is_ignored(tmp_path, monkeypatch):
    from fi.alk.harness import spend

    monkeypatch.setattr(spend, "_stages", {})
    client = BuilderClient()
    runtime = _runtime(tmp_path, client, monkeypatch)
    runtime.conversation = SpendingConversation(tmp_path, writes=False)
    (runtime.workspace / ".futureagi-turn-endings.json").write_text("[]")

    _turn(runtime, {"content": "hello"})

    completed = client.events[-1]
    assert completed["kind"] == "turn_completed"
    assert completed["payload"]["outcome"] == "success"
    assert completed["payload"]["usage"]["tokens_in"] == 40
    endings = _runtime(tmp_path, client, monkeypatch)._read_turn_endings()
    assert list(endings) == ["m-1"]


def test_a_malformed_persisted_ending_is_skipped_and_reported(
    tmp_path, monkeypatch, capsys
):
    runtime = _runtime(tmp_path, BuilderClient(), monkeypatch)
    good = {
        "command_message_id": "m-1",
        "outcome": "success",
        "usage": {"tokens_in": 4},
    }
    endings = {
        "m-1": good,
        "m-2": {"command_message_id": "other", "outcome": "success"},
        "m-3": {"command_message_id": "m-3", "outcome": "done"},
        "m-4": {"command_message_id": "m-4", "outcome": "failed", "usage": "free"},
    }
    (tmp_path / ".futureagi-turn-endings.json").write_text(json.dumps(endings))

    assert runtime._read_turn_endings() == {"m-1": good}
    # A malformed ending is not replayed: the turn gets a bare ending, never the forged one.
    assert runtime._turn_ending("m-2") == {"command_message_id": "m-2"}
    reported = capsys.readouterr().out
    assert all(key in reported for key in ("m-2", "m-3", "m-4"))


def test_prove_scenarios_records_each_proof(tmp_path):
    from test_nudge_turn import _suite

    from fi.alk.harness.proofs import PROOFS, load_proofs
    from fi.alk.harness.scenario_tools import load_scenarios

    root = _suite(tmp_path, "adds-a-big-mac", "adds-one-big-mac")
    (root / PROOFS).unlink(missing_ok=True)
    server = builder.suite_server(root, load_scenarios(root))
    prove = next(one for one in server.tools if one.name == "prove_scenarios")

    said = asyncio.run(prove.handler({"names": ["adds-a-big-mac", "not-there"]}))

    proofs = load_proofs(root)
    assert "adds-a-big-mac: holds" in said["content"][0]["text"]
    assert set(proofs) == {"adds-a-big-mac"}
    assert (
        proofs["adds-a-big-mac"]["holds"] is True
        and proofs["adds-a-big-mac"]["proved_at"]
    )


def test_proving_an_old_case_again_keeps_it_as_written(tmp_path):
    from test_nudge_turn import _edit_scenario, _suite

    from fi.alk.harness.proofs import load_proofs
    from fi.alk.harness.scenario_tools import load_scenarios

    root = _suite(tmp_path, "adds-a-big-mac")
    _edit_scenario(root, "adds-a-big-mac", negative_controls=[])
    server = builder.suite_server(root, load_scenarios(root))
    prove = next(one for one in server.tools if one.name == "prove_scenarios")

    asyncio.run(prove.handler({"names": ["adds-a-big-mac"]}))

    entry = load_proofs(root)["adds-a-big-mac"]
    assert (entry["kept_as_written"], entry["blocked_reason"]) == (True, "no_negative_control")


def test_a_write_after_the_last_report_runs_the_checks_again(tmp_path, monkeypatch):
    from test_nudge_turn import _break_scenario

    async def act(stage):
        _called(stage, "report_update")
        await _tool(stage, "nudge", "report_update").handler(
            {"changed": False, "notes": "fits"}
        )
        _called(stage, "submit_scenario")
        _break_scenario(tmp_path / "work", "adds-a-big-mac")
        _called(stage, "find_scenarios")

    _runtime, client, _conversation, _asked = _rebuild(
        tmp_path, monkeypatch, "suite", act
    )

    result = client.results[-1]
    assert result["checks"]["passed"] is False
    assert [one["item"] for one in result["checks"]["problems"]] == ["adds-a-big-mac"]
    assert result["changed"] is True and result["notes"] == (
        "fits (changed after this report; checks re-run at the end of the turn)"
    )


def test_a_tool_added_without_saving_the_world_fails_the_report(
    tmp_path, monkeypatch
):
    from test_nudge_turn import _add_tool

    async def act(stage):
        _add_tool(tmp_path / "work", "send_otp")
        await _tool(stage, "nudge", "report_update").handler(
            {"changed": True, "notes": "added send_otp"}
        )

    _runtime, client, _conversation, _asked = _rebuild(
        tmp_path, monkeypatch, "environment", act
    )

    result = client.results[-1]
    assert result["checks"]["passed"] is False
    assert [(one["item"], one["kind"]) for one in result["checks"]["problems"]] == [
        ("send_otp", "world")
    ]
    # The turn added it and no sub-goal names it: a prompt to look, not a gate.
    assert any("tool send_otp was added" in one for one in result["checks"]["warnings"])


def test_world_changes_fail_the_report_until_the_world_is_saved(tmp_path, monkeypatch):
    import test_nudge_turn

    from fi.alk.harness.simulator import save_simulator_prompt

    suite = test_nudge_turn._suite

    def _checked_suite(root: Path, *names: str) -> Path:
        suite(root, *names)
        test_nudge_turn._set_manifest(
            root,
            world_checks={
                "menu-has-items": "def check(world):\n"
                "    return None if world.state().get('menu') else 'no menu'\n"
            },
        )
        save_simulator_prompt(
            "You are a customer described by {{ persona }}. Follow {{ instruction }} in a "
            "natural multi-turn conversation. Never invent the assistant's responses or claim "
            "a tool result you have not heard. Ask a concise follow-up when needed and end "
            "once the task resolves.",
            root,
        )
        return root

    monkeypatch.setattr(test_nudge_turn, "_suite", _checked_suite)
    seen: dict = {}

    async def act(stage):
        seeded = await _tool(stage, "world", "seed").handler(
            {"table": "menu", "rows": [{"id": "fries"}]}
        )
        assert not seeded.get("is_error"), seeded
        seen["unsaved"] = await _tool(stage, "nudge", "report_update").handler(
            {"changed": True, "notes": "seeded fries"}
        )
        seen["saved"] = await _tool(stage, "world", "save_world").handler({})
        await _tool(stage, "nudge", "report_update").handler(
            {"changed": True, "notes": "seeded fries"}
        )

    _runtime, client, _conversation, _asked = _rebuild(
        tmp_path, monkeypatch, "environment", act
    )

    assert seen["unsaved"].get("is_error")
    assert '"kind": "world"' in seen["unsaved"]["content"][0]["text"]
    assert not seen["saved"].get("is_error"), seen["saved"]
    assert client.results[-1]["checks"]["passed"] is True


_OLD_SEED_CHECKS = {
    "seed_matches_source": "def check(world):\n"
    "    ids = sorted(row['id'] for row in world.state().get('menu') or [])\n"
    "    return None if ids == ['big_mac'] else f'menu is {ids}'\n",
    "key_balances": "def check(world):\n"
    "    rows = world.state().get('wallet') or []\n"
    "    dana = [row['balance'] for row in rows if row['rider'] == 'dana']\n"
    "    return None if dana == [60.0] else f'dana holds {dana}'\n",
}
_NEW_SEED = (
    "INSERT INTO menu (id) VALUES ('big_mac');\n"
    "INSERT INTO menu (id) VALUES ('fries');\n"
    "INSERT INTO wallet (rider, balance) VALUES ('dana', 5.00);\n"
)


def _seed_rebuild(tmp_path, monkeypatch, act, checks=_OLD_SEED_CHECKS):
    """An environment rebuild whose world checks pin the old seed: big_mac only, dana 60."""
    import test_nudge_turn

    from fi.alk.harness.simulator import save_simulator_prompt
    from fi.alk.harness.world.snapshot import read_manifest, restore, save

    suite = test_nudge_turn._suite

    def _old_seed_suite(root: Path, *names: str) -> Path:
        suite(root, *names)
        world = restore(root)
        world.connection.executescript(
            "CREATE TABLE wallet(rider TEXT PRIMARY KEY, balance REAL);"
            "INSERT INTO wallet VALUES ('dana', 60.0);"
        )
        world.connection.commit()
        save(
            world,
            root,
            notes="old seed",
            sequences=list(read_manifest(root).get("sequences") or []),
            world_checks=checks,
        )
        save_simulator_prompt(
            "You are a customer described by {{ persona }}. Follow {{ instruction }} in a "
            "natural multi-turn conversation. Never invent the assistant's responses or claim "
            "a tool result you have not heard. Ask a concise follow-up when needed and end "
            "once the task resolves.",
            root,
        )
        return root

    monkeypatch.setattr(test_nudge_turn, "_suite", _old_seed_suite)
    return _rebuild(tmp_path, monkeypatch, "environment", act)


def _reseed(stage):
    async def run():
        seeded = await _tool(stage, "world", "seed").handler(
            {"table": "menu", "rows": [{"id": "fries"}]}
        )
        changed = await _tool(stage, "world", "change_data").handler(
            {"sql": "UPDATE wallet SET balance = 5.0 WHERE rider = 'dana'"}
        )
        assert not seeded.get("is_error") and not changed.get("is_error"), changed

    return run()


def test_a_seed_change_rewrites_the_world_checks_that_pin_the_old_seed(
    tmp_path, monkeypatch
):
    from fi.alk.harness.world.snapshot import read_manifest

    seen: dict = {}
    menu = (
        "def check(world):\n"
        "    ids = sorted(row['id'] for row in world.state().get('menu') or [])\n"
        "    return None if ids == ['big_mac', 'fries'] else f'menu is {ids}'\n"
    )
    balances = _OLD_SEED_CHECKS["key_balances"].replace("[60.0]", "[5.0]")

    async def act(stage):
        (tmp_path / "source" / "db").mkdir(parents=True)
        (tmp_path / "source" / "db" / "seed.sql").write_text(_NEW_SEED)
        seen["granted"] = set(stage.spec.granted())
        await _reseed(stage)
        seen["refused"] = await _tool(stage, "world", "save_world").handler({})
        for name, code, quote in (
            ("seed_matches_source", menu, "INSERT INTO menu (id) VALUES ('fries');"),
            ("key_balances", balances, "VALUES ('dana', 5.00);"),
        ):
            edited = await _tool(stage, "world", "add_world_check").handler(
                {
                    "name": name,
                    "code": code,
                    "source_path": "db/seed.sql",
                    "source_quote": quote,
                }
            )
            assert not edited.get("is_error"), edited
        seen["saved"] = await _tool(stage, "world", "save_world").handler({})
        seen["report"] = await _tool(stage, "nudge", "report_update").handler(
            {"changed": True, "notes": "new seed rows"}
        )

    _runtime, client, _conversation, _asked = _seed_rebuild(tmp_path, monkeypatch, act)

    assert "mcp__world__add_world_check" in seen["granted"]
    refused = seen["refused"]["content"][0]["text"]
    assert seen["refused"].get("is_error")
    assert "key_balances" in refused and "seed_matches_source" in refused
    assert not seen["saved"].get("is_error"), seen["saved"]
    assert not seen["report"].get("is_error"), seen["report"]
    checks = read_manifest(tmp_path / "work")["world_checks"]
    assert checks == {"seed_matches_source": menu, "key_balances": balances}
    result = client.results[-1]
    assert result["checks"]["passed"] is True
    assert result["checks"]["warnings"] == [
        "world checks changed: key_balances (cites db/seed.sql), "
        "seed_matches_source (cites db/seed.sql)"
    ]


def test_a_world_check_edit_that_cites_no_seed_change_is_refused(tmp_path, monkeypatch):
    from fi.alk.harness.world.snapshot import read_manifest

    seen: dict = {}
    weakened = (
        "def check(world):\n    return None if world.state().get('menu') else 'no'\n"
    )

    async def act(stage):
        (tmp_path / "source" / "db").mkdir(parents=True)
        (tmp_path / "source" / "db" / "seed.sql").write_text(
            "INSERT INTO menu (id) VALUES ('big_mac');\n"
        )
        await _reseed(stage)
        tool = _tool(stage, "world", "add_world_check")
        seen["uncited"] = await tool.handler(
            {"name": "seed_matches_source", "code": weakened}
        )
        seen["unchanged"] = await tool.handler(
            {
                "name": "seed_matches_source",
                "code": weakened,
                "source_path": "db/seed.sql",
                "source_quote": "INSERT INTO menu (id) VALUES ('fries');",
            }
        )
        seen["saved"] = await _tool(stage, "world", "save_world").handler({})
        await _tool(stage, "nudge", "report_update").handler(
            {"changed": True, "notes": "fries"}
        )

    _runtime, client, _conversation, _asked = _seed_rebuild(tmp_path, monkeypatch, act)

    assert seen["uncited"].get("is_error") and seen["unchanged"].get("is_error")
    assert "does not occur in db/seed.sql" in seen["unchanged"]["content"][0]["text"]
    assert seen["saved"].get("is_error")
    assert read_manifest(tmp_path / "work")["world_checks"] == _OLD_SEED_CHECKS
    result = client.results[-1]
    assert result["checks"]["passed"] is False
    assert not result["checks"]["warnings"]


def test_a_rebuild_that_leaves_out_a_seeded_row_fails_until_it_is_seeded(
    tmp_path, monkeypatch
):
    seen: dict = {}

    async def act(stage):
        (tmp_path / "source" / "db").mkdir(parents=True)
        (tmp_path / "source" / "db" / "seed.sql").write_text(
            "INSERT INTO menu (id) VALUES ('big_mac');\n"
            "INSERT INTO bookings (ref, status) VALUES ('UB7F3A2C91', 'matched');\n"
        )
        schema = await _tool(stage, "world", "create_schema").handler(
            {"sql": "CREATE TABLE bookings(ref TEXT PRIMARY KEY, status TEXT);"}
        )
        assert not schema.get("is_error"), schema
        for key in ("left_out", "seeded"):
            if key == "seeded":
                await _tool(stage, "world", "seed").handler(
                    {
                        "table": "bookings",
                        "rows": [{"ref": "UB7F3A2C91", "status": "matched"}],
                    }
                )
            saved = await _tool(stage, "world", "save_world").handler({})
            assert not saved.get("is_error"), saved
            seen[key] = await _tool(stage, "nudge", "report_update").handler(
                {"changed": True, "notes": key}
            )

    _runtime, client, conversation, _asked = _seed_rebuild(tmp_path, monkeypatch, act)

    assert "every row the agent's current seed inserts" in conversation.messages[0]
    assert seen["left_out"].get("is_error")
    left_out = seen["left_out"]["content"][0]["text"]
    assert "UB7F3A2C91" in left_out and "db/seed.sql" in left_out
    assert not seen["seeded"].get("is_error"), seen["seeded"]
    assert client.results[-1]["checks"]["passed"] is True


def test_a_seed_row_in_a_table_the_old_world_kept_empty_is_reproduced(
    tmp_path, monkeypatch
):
    from fi.alk.harness.world.snapshot import read_manifest

    seen: dict = {}
    empty_cart = {
        "seed_matches_source": "def check(world):\n"
        "    st = world.state()\n"
        "    if sorted(row['id'] for row in st.get('menu') or []) != ['big_mac']:\n"
        "        return 'menu is not the seed menu'\n"
        "    return 'cart is not empty at the start' if st.get('cart') else None\n"
    }
    seeded_cart = (
        "def check(world):\n"
        "    st = world.state()\n"
        "    if sorted(row['id'] for row in st.get('menu') or []) != ['big_mac']:\n"
        "        return 'menu is not the seed menu'\n"
        "    cart = [row['item_id'] for row in st.get('cart') or []]\n"
        "    return None if cart == ['big_mac'] else f'cart is {cart}'\n"
    )

    async def act(stage):
        (tmp_path / "source" / "db").mkdir(parents=True)
        (tmp_path / "source" / "db" / "seed.sql").write_text(
            "INSERT INTO menu (id) VALUES ('big_mac');\n"
            "INSERT INTO cart (item_id) VALUES ('big_mac');\n"
        )
        seeded = await _tool(stage, "world", "seed").handler(
            {"table": "cart", "rows": [{"item_id": "big_mac"}]}
        )
        assert not seeded.get("is_error"), seeded
        seen["refused"] = await _tool(stage, "world", "save_world").handler({})
        edited = await _tool(stage, "world", "add_world_check").handler(
            {
                "name": "seed_matches_source",
                "code": seeded_cart,
                "source_path": "db/seed.sql",
                "source_quote": "INSERT INTO cart (item_id) VALUES ('big_mac');",
            }
        )
        assert not edited.get("is_error"), edited
        seen["saved"] = await _tool(stage, "world", "save_world").handler({})
        await _tool(stage, "nudge", "report_update").handler(
            {"changed": True, "notes": "seeded the open cart"}
        )

    _runtime, client, _conversation, _asked = _seed_rebuild(
        tmp_path, monkeypatch, act, checks=empty_cart
    )

    assert seen["refused"].get("is_error")
    assert "seed_matches_source" in seen["refused"]["content"][0]["text"]
    assert not seen["saved"].get("is_error"), seen["saved"]
    manifest = read_manifest(tmp_path / "work")
    assert manifest["tables"]["cart"] == 1
    assert manifest["world_checks"] == {"seed_matches_source": seeded_cart}
    assert client.results[-1]["checks"]["passed"] is True


def test_a_report_after_the_last_write_stands(tmp_path, monkeypatch):
    async def act(stage):
        _called(stage, "submit_scenario")
        _called(stage, "report_update")
        await _tool(stage, "nudge", "report_update").handler(
            {"changed": False, "notes": "fits"}
        )
        _called(stage, "check_health")

    _runtime, client, _conversation, _asked = _rebuild(
        tmp_path, monkeypatch, "suite", act
    )

    result = client.results[-1]
    assert result["checks"]["passed"] is True and result["changed"] is False


def test_a_late_write_whose_checks_cannot_run_lands_no_result(tmp_path, monkeypatch):
    from fi.alk.harness import nudge

    async def act(stage):
        await _tool(stage, "nudge", "report_update").handler(
            {"changed": True, "notes": "fits"}
        )
        _called(stage, "submit_scenario")

        def broken(*_args, **_kwargs):
            raise RuntimeError("gate failed")

        monkeypatch.setattr(nudge, "report_update", broken)

    _runtime, client, _conversation, _asked = _rebuild(
        tmp_path, monkeypatch, "suite", act
    )

    assert client.results[-1] is None
    assert client.events[-1]["payload"]["outcome"] == "success"


def test_a_suite_rebuild_is_told_which_scenarios_are_the_persons(tmp_path, monkeypatch):
    async def act(stage):
        return None

    _runtime, _client, conversation, _asked = _rebuild(
        tmp_path, monkeypatch, "suite", act, draft_keys=("adds-a-big-mac",)
    )

    assert conversation.messages[0].endswith(
        "Scenarios the person is still editing (keep what they wrote; only carry over a "
        "renamed tool or argument): adds-a-big-mac"
    )
    assert "No scenario is being edited" not in conversation.messages[0]


def test_a_suite_rebuild_with_no_draft_says_earlier_edits_have_landed(
    tmp_path, monkeypatch
):
    async def act(stage):
        return None

    _runtime, _client, conversation, _asked = _rebuild(
        tmp_path, monkeypatch, "suite", act
    )

    assert conversation.messages[0].endswith(
        "No scenario is being edited by the person now: no list of edits in an earlier "
        "message applies any more, so repair every scenario this update breaks."
    )


def test_an_environment_rebuild_says_nothing_about_edits(tmp_path, monkeypatch):
    async def act(stage):
        return None

    _runtime, _client, conversation, _asked = _rebuild(
        tmp_path, monkeypatch, "environment", act
    )

    assert "being edited" not in conversation.messages[0]
    assert "still editing" not in conversation.messages[0]


def test_a_suite_rebuild_can_add_a_scenario(tmp_path, monkeypatch):
    from test_nudge_turn import _scenario

    from fi.alk.harness.scenario_tools import load_scenarios

    seen: dict = {}

    async def act(stage):
        await _tool(stage, "scenarios", "aim_for").handler({"count": 2})
        # A rebuild cites where a new case comes from, as any builder submit does.
        assumed = [{"kind": "assumption", "quote": "Customers order one item at a time.", "supports": "one Big Mac"}]
        seen["added"] = await _tool(stage, "scenarios", "submit_scenario").handler(
            {**_scenario("adds-one-big-mac"), "sources": assumed}
        )

    _rebuild(tmp_path, monkeypatch, "suite", act)

    assert not seen["added"].get("is_error"), seen["added"]
    assert {one.name for one in load_scenarios(tmp_path / "work")} == {
        "adds-a-big-mac",
        "adds-one-big-mac",
    }


def test_the_builder_s_submit_keeps_a_new_case_that_cites_nothing(tmp_path, monkeypatch):
    from test_nudge_turn import _scenario

    seen: dict = {}

    async def act(stage):
        await _tool(stage, "scenarios", "aim_for").handler({"count": 2})
        seen["added"] = await _tool(stage, "scenarios", "submit_scenario").handler(_scenario("adds-one-big-mac"))

    _rebuild(tmp_path, monkeypatch, "suite", act)

    assert not seen["added"].get("is_error"), seen["added"]


def test_a_replayed_rebuild_commits_the_workspace_holding_its_result(
    tmp_path, monkeypatch
):
    from fi.alk.harness.nudge import NUDGE_RESULT

    async def act(stage):
        raise AssertionError("a replayed turn does not run again")

    _runtime, client, _conversation, _asked = _rebuild(
        tmp_path,
        monkeypatch,
        "suite",
        act,
        stale_result=True,
        journal={"m-3": "completed"},
    )

    kinds = [one["kind"] for one in client.events]
    assert kinds[-2:] == ["checkpoint_committed", "turn_completed"]
    assert client.events[-1]["payload"]["replayed"] is True
    assert client.events[-2]["payload"]["digest"]
    assert client.results[-1] == {"nudge_id": "an-older-turn"}
    assert (tmp_path / "work" / NUDGE_RESULT).is_file()


@pytest.mark.parametrize("ending", ["raised", "turn_failures", "interrupted"])
def test_a_rebuild_turn_that_did_not_succeed_replays_its_own_ending(
    tmp_path, monkeypatch, ending
):
    async def act(stage):
        await _tool(stage, "nudge", "report_update").handler(
            {"changed": False, "notes": "fits"}
        )
        _called(stage, "submit_scenario")
        if ending == "raised":
            raise RuntimeError("model unavailable")
        if ending == "turn_failures":
            stage.emit_event(
                RuntimeEvent(kind="done", detail={"outcome": "failed", "error": "x"})
            )

    async def interrupted(self, turn, *, command_sequence):
        await turn
        return {"kind": "interrupt", "message_id": "m-4", "sequence": 4}

    if ending == "interrupted":
        monkeypatch.setattr(HostedChatRuntime, "_turn_until_interrupted", interrupted)

    _runtime, client, _conversation, _asked = _rebuild(
        tmp_path, monkeypatch, "suite", act, redeliver=True
    )

    journal = json.loads(
        (tmp_path / "work" / ".futureagi-conversation.json").read_text()
    )
    assert journal == {"m-3": "ended"}
    # The turn's last workspace holds no result, so nothing of it can land.
    assert client.results[-1] is None
    replay = client.events[client.redelivered_at :]
    assert [one["kind"] for one in replay] == ["turn_completed"]
    # The ending the turn first reported, usage included: never a success.
    first = next(
        one
        for one in client.events[: client.redelivered_at]
        if one["kind"] == "turn_completed"
    )
    assert replay[0]["payload"] == first["payload"]
    assert replay[0]["payload"]["outcome"] in {"failed", "interrupted"}
    assert "usage" in replay[0]["payload"]


@pytest.mark.parametrize("ending", ["raised", "turn_failures"])
@pytest.mark.parametrize("mutated", [True, False])
def test_failed_turn_progress_mark_routes_to_partial_or_failed_counter(
    tmp_path, monkeypatch, ending, mutated
):
    async def act(stage):
        if mutated:
            target = tmp_path / "work" / "scenarios" / "x" / "scenario.json"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text('{"id": "x"}', encoding="utf-8")
        else:
            await _tool(stage, "nudge", "report_update").handler(
                {"changed": False, "notes": "no workspace change"}
            )
        if ending == "raised":
            raise RuntimeError("model unavailable")
        stage.emit_event(
            RuntimeEvent(kind="done", detail={"outcome": "failed", "error": "model 403"})
        )

    runtime, _client, _conversation, _asked = _rebuild(
        tmp_path, monkeypatch, "suite", act
    )
    if mutated:
        assert runtime._partial_turns == 1
        assert runtime._failed_turns == 0
    else:
        assert runtime._partial_turns == 0
        assert runtime._failed_turns == 1


@pytest.mark.parametrize("turn_delay", [0, 0.6])
def test_successful_turn_clears_failed_and_partial_counters(tmp_path, monkeypatch, turn_delay):
    async def act(stage):
        # Slow turns also poll the client's command queue before completing.
        await asyncio.sleep(turn_delay)
        await _tool(stage, "nudge", "report_update").handler(
            {"changed": False, "notes": "ok"}
        )

    runtime, _client, _conversation, _asked = _rebuild(
        tmp_path, monkeypatch, "suite", act
    )
    runtime._failed_turns = 2
    runtime._partial_turns = 3
    runtime._last_failure_error = "RuntimeError"
    asyncio.run(
        runtime._handle(
            {
                "sequence": 99,
                "message_id": "m-success-reset",
                "kind": "continue",
                "payload": {"content": "carry on"},
            }
        )
    )
    assert runtime._failed_turns == 0
    assert runtime._partial_turns == 0
    assert runtime._last_failure_error == ""


def test_repeated_failing_turns_through_carry_on_back_off_and_write_failure(
    tmp_path, monkeypatch
):
    from fi.alk.harness import hosted_chat_entrypoint as entrypoint
    from fi.alk.harness.failure_file import FAILURE_FILE
    from fi.alk.harness.hosted_chat_entrypoint import _FAILED_TURN_BACKOFF_SECONDS

    clock = [1000.0]
    monkeypatch.setattr(entrypoint.time, "monotonic", lambda: clock[0])
    attempts = 0

    async def act(stage):
        nonlocal attempts
        attempts += 1
        raise RuntimeError("gateway 403")

    runtime, client, _conversation, _asked = _rebuild(
        tmp_path, monkeypatch, "suite", act
    )
    client.turn_context = {
        **client.turn_context,
        "capabilities": {**client.turn_context.get("capabilities", {}), "control_only": True},
        "status": {"state": "running"},
    }
    runtime._what_exists = lambda: (False, False)
    runtime._after_saved = lambda: None

    # _rebuild already ran the initial failing turn (1 failure).
    assert attempts == 1
    assert runtime._failed_turns == 1

    for wait in _FAILED_TURN_BACKOFF_SECONDS:
        # Before the backoff window expires, _carry_on returns False without running a turn.
        clock[0] += wait - 0.1
        assert asyncio.run(runtime._carry_on()) is False
        assert not (runtime.workspace / FAILURE_FILE).exists()

        # Once the backoff expires, _carry_on drives _handle -> failing turn.
        clock[0] += 0.2
        assert asyncio.run(runtime._carry_on()) is True

    assert attempts == len(_FAILED_TURN_BACKOFF_SECONDS) + 1
    assert runtime._failed_turns == len(_FAILED_TURN_BACKOFF_SECONDS) + 1
    assert not (runtime.workspace / FAILURE_FILE).exists()

    # After exhausting all backoff retries, the next _carry_on writes FAILURE_FILE and notifies chat.
    assert asyncio.run(runtime._carry_on()) is False
    assert attempts == len(_FAILED_TURN_BACKOFF_SECONDS) + 1
    failure = json.loads((runtime.workspace / FAILURE_FILE).read_text(encoding="utf-8"))
    assert failure["code"] == "model_unavailable"
    assert failure["domain"] == "infrastructure"
    assert failure["retryable"] is True
    assert "RuntimeError" in failure["message"]
    assert any(
        event["kind"] == "assistant_message"
        and event["payload"].get("error") == "model_unavailable"
        and event["payload"].get("text") == failure["message"]
        for event in client.events
    )


def test_a_cut_off_rebuild_turn_keeps_no_result(tmp_path, monkeypatch):
    async def act(stage):
        raise AssertionError("a retried rebuild turn does not run again")

    _runtime, client, _conversation, _asked = _rebuild(
        tmp_path,
        monkeypatch,
        "suite",
        act,
        stale_result=True,
        journal={"m-3": "retried"},
    )

    journal = json.loads(
        (tmp_path / "work" / ".futureagi-conversation.json").read_text()
    )
    assert journal == {"m-3": "ended"} and client.results[-1] is None
    assert client.events[-1]["payload"]["interrupted"] is True


def test_a_rebuild_turn_answered_again_starts_without_its_earlier_result(
    tmp_path, monkeypatch
):
    from fi.alk.harness.nudge import NUDGE_RESULT

    seen: dict = {}

    async def act(stage):
        seen["result_at_start"] = (tmp_path / "work" / NUDGE_RESULT).exists()
        _called(stage, "submit_scenario")

    _runtime, client, _conversation, _asked = _rebuild(
        tmp_path,
        monkeypatch,
        "suite",
        act,
        stale_result=True,
        journal={"m-3": "started"},
        resumed=True,
    )

    # The session database came back as the cleaned copy, so nothing is resumed from it.
    assert client.events[0]["payload"]["resumed"] is False
    # The report lived in the lost process: without a new one nothing lands.
    assert seen["result_at_start"] is False
    assert client.results[-1] is None


def test_aim_for_in_a_suite_rebuild_only_raises_the_count(tmp_path, monkeypatch):
    from fi.alk.harness.nudge import REBUILD_ADDS_AT_MOST, aim_refusal

    said: dict = {}

    async def act(stage):
        aim = _tool(stage, "scenarios", "aim_for").handler
        said["alike"] = await aim({"count": 2, "people": "alike"})
        said["asked"] = await aim({"count": 2, "asked_for": {"task": ["add"]}})
        said["far"] = await aim({"count": 2 + REBUILD_ADDS_AT_MOST})
        said["near"] = await aim({"count": 1 + REBUILD_ADDS_AT_MOST})

    _rebuild(tmp_path, monkeypatch, "suite", act)

    for refused in ("alike", "asked", "far"):
        assert said[refused].get("is_error"), said[refused]
    assert not said["near"].get("is_error"), said["near"]
    assert aim_refusal({"count": 2}, 3, 3)


@pytest.mark.parametrize("kind", ["builder", "coordinator"])
def test_a_stored_session_the_provider_will_not_resume_opens_fresh(kind):
    from fi.alk.harness.backends.base import ConversationSession, SessionSpec
    from fi.alk.harness.hosted_chat_entrypoint import CoordinatorConversation
    from fi.alk.harness.session import Stage

    starts: list = []

    class Session:
        def __init__(self, spec):
            self.resuming = spec.conversation.resume_session_id

        async def start(self):
            starts.append(self.resuming)
            if self.resuming:
                raise RuntimeError(f"No conversation found with session ID {self.resuming}")

        async def stop(self):
            pass

    class Backend:
        def create(self, spec):
            return Session(spec)

    conversation = ConversationSession(
        app_name="alk", user_id="u", session_id="s", resume_session_id="sdk-1"
    )
    stage = Stage(
        SessionSpec(system_prompt="", conversation=conversation),
        name=kind,
        backend=Backend(),
    )

    async def say(message, on_event=None):
        return f"heard {message}"

    stage.say = say  # type: ignore[method-assign]

    async def open_stage(*, resume=True):
        return stage

    chat = (
        BuilderConversation(open_stage)
        if kind == "builder"
        else CoordinatorConversation(stage)
    )
    assert asyncio.run(chat.say("hi")) == "heard hi"
    assert starts == ["sdk-1", None]
    assert conversation.resume_session_id is None


def test_enter_resume_fallback_logs_redacted_warning_without_traceback(
    caplog, capsys
):
    import logging

    from fi.alk.harness.backends.base import ConversationSession, SessionSpec
    from fi.alk.harness.hosted_chat_entrypoint import (
        BuilderConversation,
        CoordinatorConversation,
    )
    from fi.alk.harness.session import Stage

    secret = "sk-ant-api03-SECRETTOKENVALUE1234567890"

    # Case 1: _enter() resume failure logs redacted warning with stale_id, no traceback on stderr.
    class _EnterFailSession:
        def __init__(self, spec):
            self.resuming = spec.conversation.resume_session_id

        async def start(self):
            if self.resuming:
                raise RuntimeError(
                    f"No conversation found with session ID {self.resuming} token={secret}\nsecond line"
                )

        async def stop(self):
            pass

    class _EnterFailBackend:
        def create(self, spec):
            return _EnterFailSession(spec)

    conv1 = ConversationSession(
        app_name="alk", user_id="u", session_id="s", resume_session_id="sdk-stale-1"
    )
    stage1 = Stage(
        SessionSpec(system_prompt="", conversation=conv1),
        name="coordinator",
        backend=_EnterFailBackend(),
    )

    async def _say_ok(message, on_event=None):
        return f"ok:{message}"

    stage1.say = _say_ok  # type: ignore[method-assign]
    coord = CoordinatorConversation(stage1)

    with caplog.at_level(logging.WARNING, logger="fi.alk.harness.hosted_chat_entrypoint"):
        assert asyncio.run(coord.say("hello")) == "ok:hello"
    err1 = capsys.readouterr().err
    assert "Traceback (most recent call last):" not in err1
    assert any(
        "sdk-stale-1" in rec.getMessage() and secret not in rec.getMessage()
        for rec in caplog.records
    )

    # Case 2 & 3: BuilderConversation.say() fallback both with resume_session_id set and with None.
    for stale_id in ("sdk-stale-2", None):
        caplog.clear()
        attempts = 0

        class _NoopSession:
            async def start(self):
                pass

            async def stop(self):
                pass

        class _NoopBackend:
            def create(self, spec):
                return _NoopSession()

        async def _open_stage(*, resume=True):
            conv = (
                ConversationSession(
                    app_name="alk",
                    user_id="u",
                    session_id="s",
                    resume_session_id=stale_id if resume else None,
                )
                if stale_id is not None
                else None
            )
            st = Stage(
                SessionSpec(system_prompt="", conversation=conv),
                name="builder",
                backend=_NoopBackend(),
            )

            async def _flaky_say(message, on_event=None):
                nonlocal attempts
                attempts += 1
                if attempts == 1:
                    raise RuntimeError(
                        f"CLIConnectionError: broken pipe token={secret} https://user:{secret}@api.example/v1"
                    )
                return f"fresh:{message}"

            st.say = _flaky_say  # type: ignore[method-assign]
            return st

        builder_chat = BuilderConversation(_open_stage)
        with caplog.at_level(
            logging.WARNING, logger="fi.alk.harness.hosted_chat_entrypoint"
        ):
            assert asyncio.run(builder_chat.say("hi")) == "fresh:hi"
        err_out = capsys.readouterr().err
        assert "Traceback (most recent call last):" not in err_out
        assert len(caplog.records) >= 1
        msg = caplog.records[-1].getMessage()
        assert secret not in msg
        if stale_id is not None:
            assert stale_id in msg
        else:
            assert "before first reply" in msg


def test_reading_a_run_can_wait_until_it_has_finished(tmp_path, monkeypatch):
    client = BuilderClient()
    states = iter(["running", "running", "completed"])

    async def runs(run_id, limit):
        if run_id == "unknown":
            return {"error": "no Run with that id belongs to this environment"}
        return {"run_id": run_id, "state": next(states), "calls": []}

    async def no_sleep(_delay):
        return None

    client.runs = runs
    monkeypatch.setattr(asyncio, "sleep", no_sleep)
    runtime = _runtime(tmp_path, client, monkeypatch)
    read = next(spec for spec in runtime._builder_platform_server().tools if spec.name == "read_runs").handler

    result = asyncio.run(read({"run_id": "r-1", "wait": True}))

    assert '"completed"' in result["content"][0]["text"]
    assert "no Run" in asyncio.run(read({"run_id": "unknown", "wait": True}))["content"][0]["text"]


def test_waiting_on_a_run_never_outlasts_the_turn_it_waits_in():
    from fi.alk.harness.hosted_chat_entrypoint import _RUN_POLL_SECONDS, _RUN_WAIT_SECONDS
    from fi.alk.harness.hosted_conversation import _UNAVAILABLE_BUDGET_SECONDS
    from fi.alk.harness.session import STAGE_IDLE_TIMEOUT_SECONDS

    assert _RUN_WAIT_SECONDS + _RUN_POLL_SECONDS + _UNAVAILABLE_BUDGET_SECONDS < STAGE_IDLE_TIMEOUT_SECONDS


def test_the_build_and_its_check_change_without_asking_and_a_question_gets_no_one(tmp_path, monkeypatch):
    from fi.alk.harness.backends import ToolSpec

    client = BuilderClient()
    runtime = _runtime(tmp_path, client, monkeypatch)
    calls = []

    async def handler(args):
        calls.append(args)
        return {"content": [{"type": "text", "text": "kept"}]}

    (tmp_path / "scenarios" / "one").mkdir(parents=True, exist_ok=True)
    (tmp_path / "scenarios" / "one" / "scenario.json").write_text(
        json.dumps(
            {
                "name": "one",
                "branch": "the account is on hold",
                "instruction": "Order one Big Mac. Ask whether it is safe for a peanut allergy first.",
                "fixture": {"allergy": "peanut"},
                "persona": {"name": "Asha", "gender": "female", "languages": ["French"]},
                "solution": [{"tool": "a"}],
            }
        )
    )
    drop = runtime._confirmed(ToolSpec("drop_scenarios", "", {}, handler))
    submit = runtime._confirmed(ToolSpec("submit_scenario", "", {}, handler))
    runtime._from_platform = True
    person = {"name": "Asha", "gender": "female", "languages": ["French"]}
    corrected = {"name": "one", "branch": "the account is on hold", "persona": person, "solution": [{"tool": "b"}]}
    assert asyncio.run(submit.handler(corrected)).get("is_error") is None
    assert asyncio.run(submit.handler({**corrected, "branch": "a lost item"}))["is_error"] is True
    for situation in (
        {"instruction": "Order one Big Mac. Do not ask about allergies."},
        {"fixture": {"allergy": "none"}},
        {"persona": {"name": "Ravi", "gender": "male"}},
        {"persona": {**person, "languages": ["English"]}},
        {"persona": None},
    ):
        assert asyncio.run(submit.handler({**corrected, **situation}))["is_error"] is True
    assert asyncio.run(drop.handler({"names": ["one"]}))["is_error"] is True
    answer = asyncio.run(runtime._ask("AskUserQuestion", {"question": "Which?"}, None))
    assert "Nobody answers" in answer["content"][0]["text"]
    assert calls == [corrected]


def test_finished_message_reports_counts(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from fi.alk.harness import scenario_tools
    from fi.alk.harness.proofs import record_proof
    from fi.alk.harness.prove import Proof

    monkeypatch.setenv("ALK_HARNESS", "claude")
    policy = tmp_path / "policy.yaml"
    policy.write_text(
        "schema_version: 1\nharness_chat:\n  enabled: true\n  stages:\n    builder:\n      enabled: true\n",
        encoding="utf-8",
    )
    workspace = tmp_path / "authoring"
    workspace.mkdir()

    class LiveBuildClient(BuilderClient):
        def __init__(self):
            super().__init__()
            self.turn_context = {**self.capabilities.turn_context, "capabilities": {"control_only": True}}

        async def overview(self):
            return {}

    runtime = HostedChatRuntime(
        client=LiveBuildClient(),  # type: ignore[arg-type]
        policy=load_chat_policy(policy),
        workspace=workspace,
        source=tmp_path,
        job={"metadata": {"agent_name": "demo"}, "scenario_count": 10},
    )
    stage = asyncio.run(runtime._open_builder())
    finish = next(one for one in stage.spec.servers["platform"].tools if one.name == "finish_build")
    # Every solution uses only the two in-process tools, which have no endpoint: each step is assumed.
    kept = [SimpleNamespace(name=f"case-{n}", scenario_key=f"case-{n}") for n in range(10)]
    for one in kept:
        not_run = [{"name": "wrong", "why": "orders twice", "failed": True, "held": [], "assumed": ["place_order"]}]
        proof = Proof(
            ready=True, solvable=True, vacuous=False, assumed=["place_order", "search_books"], controls=not_run
        )
        record_proof(workspace, one.scenario_key, proof, solution_steps=2)
    monkeypatch.setattr(runtime, "_what_exists", lambda: (True, True))
    monkeypatch.setattr(runtime, "_after_saved", lambda **kwargs: None)
    monkeypatch.setattr(scenario_tools, "load_scenarios", lambda path: kept)
    monkeypatch.setattr(builder, "suite_health", lambda *args, **kwargs: [])

    said = asyncio.run(finish.handler({}))["content"][0]["text"]

    assert "0 proved, 10 kept as written (place_order, search_books), 0 not proved" in said
    assert said.endswith(
        "It is now being validated against the running agent and sealed; the environment opens when that "
        "is done, and this conversation carries on there."
    )
    finished = json.loads((workspace / ".futureagi-build-finished.json").read_text(encoding="utf-8"))
    assert finished["proofs"] == {"proved": 0, "kept_as_written": 10, "not_proved": 0}


def _finished_runtime(tmp_path):
    policy = tmp_path / "policy.yaml"
    policy.write_text(
        "schema_version: 1\nharness_chat:\n  enabled: true\n  stages:\n    builder:\n      enabled: true\n",
        encoding="utf-8",
    )
    workspace = tmp_path / "authoring"
    workspace.mkdir()
    runtime = HostedChatRuntime(
        client=BuilderClient(),  # type: ignore[arg-type]
        policy=load_chat_policy(policy),
        workspace=workspace,
        source=tmp_path,
        job={"metadata": {"agent_name": "demo"}},
    )
    return runtime, workspace


def test_finished_turn_appends_code_counts(tmp_path):
    runtime, workspace = _finished_runtime(tmp_path)
    before = runtime._build_finished_stamp()
    counts = {"proved": 3, "kept_as_written": 8, "not_proved": 1}
    (workspace / ".futureagi-build-finished.json").write_text(
        json.dumps({"proofs": counts}), encoding="utf-8"
    )

    text = runtime._close_with_proof_counts("The suite is built.", before)

    assert (
        text
        == "The suite is built.\n\nProof counts: 3 proved, 8 kept as written, 1 not proved."
    )
    # A turn that did not write the finished file leaves the reply as the model wrote it.
    assert (
        runtime._close_with_proof_counts(
            "Edited one case.", runtime._build_finished_stamp()
        )
        == "Edited one case."
    )


def test_a_reply_is_followed_by_the_counts_written_by_code_whatever_it_claims(tmp_path):
    runtime, workspace = _finished_runtime(tmp_path)
    counts = {"proved": 3, "kept_as_written": 9, "not_proved": 0}
    (workspace / ".futureagi-build-finished.json").write_text(json.dumps({"proofs": counts}), encoding="utf-8")

    text = runtime._close_with_proof_counts("All 12 scenarios proved.", None)

    # The reply is never parsed; the counts that follow it are the proofs'.
    assert text == "All 12 scenarios proved.\n\nProof counts: 3 proved, 9 kept as written, 0 not proved."


def test_one_broken_scenario_does_not_block_the_save(tmp_path, monkeypatch):
    class FailedAwareClient(BuilderClient):
        def __init__(self):
            super().__init__()
            self.failed: list = []

        async def publish(self, digest, failed_scenarios=None):
            self.failed.append(failed_scenarios)
            return await super().publish(digest)

    client = FailedAwareClient()
    runtime = _runtime(tmp_path, client, monkeypatch)
    runtime.conversation = EditingConversation(tmp_path, writes=True)
    runtime._mint_published()
    sealed: list = []
    monkeypatch.setattr(
        "fi.alk.harness.bundle_author_v2.scenario_seal_problems",
        lambda root: {"broken_case": "checks/refunded.py would not compile"},
    )
    monkeypatch.setattr(
        "fi.alk.harness.bundle_author_v2.reseal_scenarios", lambda root, skip=(): sealed.append(set(skip))
    )

    _turn(runtime, {"content": "edit three cases"})

    assert sealed == [{"broken_case"}]
    assert client.failed == [[{"scenario_key": "broken_case", "reason": "checks/refunded.py would not compile"}]]
    text = _reply(client)
    assert "Put under Unsaved changes: added #41 late_driver" in text
    assert "Except 1 scenarios that could not be applied: broken_case: checks/refunded.py would not compile." in text


def test_a_folder_a_run_cannot_load_keeps_its_sealed_version(tmp_path):
    from fi.alk.harness.bundle_author_v2 import _copy_scenarios, scenario_seal_problems

    authoring = tmp_path / "authoring"
    for name, body in (("good", '{"scenario_key": "good"}'), ("broken", "{not json")):
        (authoring / "scenarios" / name).mkdir(parents=True)
        (authoring / "scenarios" / name / "scenario.json").write_text(body, encoding="utf-8")
    sealed = tmp_path / "bundle"
    (sealed / "scenarios" / "broken").mkdir(parents=True)
    (sealed / "scenarios" / "broken" / "scenario.json").write_text('{"scenario_key": "broken", "v": 1}', encoding="utf-8")

    assert "broken" in scenario_seal_problems(authoring)
    staging = tmp_path / "staging"
    staging.mkdir()
    _copy_scenarios(authoring, staging, count=2, skip=frozenset({"broken"}), sealed=sealed)

    assert json.loads((staging / "scenarios" / "broken" / "scenario.json").read_text())["v"] == 1
    assert (staging / "scenarios" / "good").is_dir()


def test_a_held_copy_never_takes_the_folder_of_a_case_written_now(tmp_path):
    from fi.alk.harness.bundle_author_v2 import _copy_scenarios

    authoring = tmp_path / "authoring"
    for name, body in (("a_broken", "{not json"), ("late", '{"scenario_key": "late"}')):
        (authoring / "scenarios" / name).mkdir(parents=True)
        (authoring / "scenarios" / name / "scenario.json").write_text(body, encoding="utf-8")
    sealed = tmp_path / "bundle"
    (sealed / "scenarios" / "late").mkdir(parents=True)
    (sealed / "scenarios" / "late" / "scenario.json").write_text('{"scenario_key": "a_broken"}', encoding="utf-8")
    staging = tmp_path / "staging"
    staging.mkdir()

    _copy_scenarios(authoring, staging, count=2, skip=frozenset({"a_broken"}), sealed=sealed)

    assert json.loads((staging / "scenarios" / "late" / "scenario.json").read_text())["scenario_key"] == "late"
    assert sorted(path.name for path in (staging / "scenarios").iterdir()) == ["late"]


def test_publish_sends_at_most_the_platform_limit_of_failed_scenarios():
    from types import SimpleNamespace

    body = _capabilities().model_dump(mode="json")
    body["endpoints"]["publish"] = body["endpoints"]["run_status"].replace("run-status", "publish")
    sent = []

    class Transport:
        def request(self, method, url, **kwargs):
            sent.append(kwargs.get("json_body"))
            return SimpleNamespace(status_code=200, body={"applied": True})

    client = ConversationClient(ConversationCapabilities.model_validate(body), transport=Transport())
    failed = [{"scenario_key": f"case-{one}", "reason": "bad check"} for one in range(250)]

    asyncio.run(client.publish("sha256:abc", failed_scenarios=failed))
    asyncio.run(client.publish("sha256:abc"))

    assert len(sent[0]["failed_scenarios"]) == 200
    assert sent[0]["failed_scenarios"][0] == {"scenario_key": "case-0", "reason": "bad check"}
    assert "failed_scenarios" not in sent[1]


def _two_agent_world(tmp_path: Path, folder: str):
    """A saved environment whose contract records ``folder``, over a repository of two agents."""
    from test_nudge_turn import _suite

    from fi.alk.harness.contract import Runtime
    from fi.alk.harness.scenario_tools import load_scenarios
    from fi.alk.harness.understand import load

    root = _suite(tmp_path / "ws", "adds-a-big-mac")
    source = tmp_path / "source"
    for name in ("a", "b"):
        (source / "agents" / name).mkdir(parents=True)
        (source / "agents" / name / "agent.py").write_text(
            f"def cancel_{name}():\n    return 'ok'\n", encoding="utf-8"
        )
    contract = load(root)
    if folder:
        contract.runtime = Runtime(source_subfolder=folder, workdir=folder)
    return root, source, contract, load_scenarios(root)


def test_the_builder_is_told_which_folder_is_the_agent(tmp_path):
    root, source, contract, _ = _two_agent_world(tmp_path, "agents/a")

    named = builder.open_builder(contract, out=root, source_root=source)
    contract.runtime = None
    whole = builder.open_builder(contract, out=root, source_root=source)

    assert "The agent lives in its folder agents/a" in named.spec.system_prompt
    assert "The agent lives in its folder" not in whole.spec.system_prompt


def test_declared_tool_evidence_must_be_in_the_agents_folder(tmp_path):
    root, source, contract, kept = _two_agent_world(tmp_path, "agents/a")
    server = builder.suite_server(root, kept, contract, source)
    declare = next(one for one in server.tools if one.name == "declare_tool")

    def declared(path: str, name: str) -> dict:
        return asyncio.run(
            declare.handler(
                {
                    "name": name,
                    "description": "cancel",
                    "evidence_file": path,
                    "evidence_quote": f"def {name}():",
                    "why": "the agent has it",
                }
            )
        )

    sibling = declared("agents/b/agent.py", "cancel_b")
    own = declared("agents/a/agent.py", "cancel_a")

    assert sibling["is_error"] and "agents/a" in sibling["content"][0]["text"]
    assert not own.get("is_error"), own


def _declare_from(tmp_path, evidence_file: str, quote: str):
    root, source, contract, kept = _two_agent_world(tmp_path, "")
    server = builder.suite_server(root, kept, contract, source)
    declare = next(one for one in server.tools if one.name == "declare_tool")
    return source, asyncio.run(
        declare.handler(
            {
                "name": "cancel_a",
                "description": "cancel",
                "evidence_file": evidence_file,
                "evidence_quote": quote,
                "why": "the agent has it",
            }
        )
    )


def test_declared_tool_evidence_never_checks_a_guess_against_a_listed_file(tmp_path):
    answers = []
    for case, make in {
        "listed": lambda src: (src / ".env").write_text("API_KEY=canary-value\n"),
        "link": lambda src: (
            (src / ".env").write_text("API_KEY=canary-value\n"),
            (src / "notes.txt").symlink_to(src / ".env"),
        ),
        "missing": lambda src: None,
    }.items():
        world = tmp_path / case
        world.mkdir()
        root, source, contract, kept = _two_agent_world(world, "")
        make(source)
        server = builder.suite_server(root, kept, contract, source)
        declare = next(one for one in server.tools if one.name == "declare_tool")
        path = "notes.txt" if case == "link" else ".env"
        for quote in ("API_KEY=canary-value", "API_KEY=c", "API_KEY=zzz"):
            answers.append(
                asyncio.run(
                    declare.handler(
                        {
                            "name": "cancel_a",
                            "description": "cancel",
                            "evidence_file": path,
                            "evidence_quote": quote,
                            "why": "x",
                        }
                    )
                )
            )

    texts = {one["content"][0]["text"] for one in answers}
    # A link is named differently from the file it points at, so its text differs only by name.
    assert all(one["is_error"] for one in answers)
    assert {t.replace("notes.txt", ".env") for t in texts} == {
        ".env is kept out of this session because it holds credentials; "
        "name a file in the agent's code or configuration"
    }


def test_declared_tool_evidence_from_a_normal_file_still_works(tmp_path):
    _, result = _declare_from(tmp_path, "agents/a/agent.py", "def cancel_a():")

    assert not result.get("is_error"), result


# -- Change review r2, A-H1: what the chat sends the platform loses URL credentials ------------------

_SECRET_URL = "https://bot:hunter2@hooks.example/v1?key=sk-1#frag"
_SEEN = "https://hooks.example/v1"
_LEAKS = ("hunter2", "bot:", "sk-1", "key=", "frag", "hun", "ter2")


def _leaks(events: list[dict]) -> list[dict]:
    return [
        one
        for one in events
        if any(leak in json.dumps(one.get("payload"), ensure_ascii=False) for leak in _LEAKS)
    ]


def _deltas(client: BuilderClient) -> list[str]:
    return [one["payload"]["text"] for one in client.events if one["kind"] == "assistant_delta"]


def test_every_event_the_pump_sends_loses_url_credentials(tmp_path, monkeypatch):
    client = BuilderClient()
    runtime = _runtime(tmp_path, client, monkeypatch)
    queue: asyncio.Queue = asyncio.Queue()
    pieces = [
        # One URL split three ways, inside its "://" and inside its password.
        "Your agent posts to https:",
        "//bot:hun",
        "ter2@hooks.example/v1?key=sk-1#frag. It also ",
        "reads https://bot:hunter2@hooks.example/v2",
    ]
    for piece in pieces[:3]:
        queue.put_nowait(RuntimeEvent(kind="text", text=piece, detail={"partial": True}))
    queue.put_nowait(RuntimeEvent(kind="tool", tool="mcp__x__Read", detail={"call_id": "r"}))
    queue.put_nowait(
        RuntimeEvent(kind="result", text=f"agent.py:3: HOOK = '{_SECRET_URL}'", detail={"call_id": "r"})
    )
    queue.put_nowait(
        RuntimeEvent(kind="artifact", detail={"path": "https://bot:hunter2@hooks.example/out/c.json"})
    )
    queue.put_nowait(RuntimeEvent(kind="text", text=pieces[3], detail={"partial": True}))
    queue.put_nowait(None)
    said: list[str] = []

    asyncio.run(
        runtime._pump_events(
            queue,
            assistant_message_id="a-1",
            fallback_invocation_id="turn-1",
            emitted_text=said,
            turn_failures=[],
        )
    )

    assert _leaks(client.events) == []
    assert "".join(_deltas(client)) == (
        f"Your agent posts to {_SEEN} It also reads https://hooks.example/v2"
    )
    # The text after the last space is held until the message ends, then
    # flushed (coalesced with any buffered prefix from the same chunk).
    assert client.events[-1]["kind"] == "assistant_delta"
    assert client.events[-1]["payload"]["text"] == "reads https://hooks.example/v2"
    results = [one["payload"] for one in client.events if one["kind"] == "tool_result"]
    assert results[0]["text"] == f"agent.py:3: HOOK = '{_SEEN}"
    assert results[1] == {"artifact": "https://hooks.example/out/c.json"}
    # The turn's own record of what was said stays as said; only what is sent is cleaned.
    assert said == pieces


class _Saying(EditingConversation):
    def __init__(self, workspace: Path, events: list[RuntimeEvent]):
        super().__init__(workspace, writes=False)
        self.events = events

    async def say(self, message, on_event=None):
        for event in self.events:
            on_event(event)


@pytest.mark.parametrize("ending", ["success", "interrupted", "failed"])
def test_the_turns_assistant_message_loses_url_credentials(tmp_path, monkeypatch, ending):
    client = BuilderClient()
    runtime = _runtime(tmp_path, client, monkeypatch)
    runtime._mint_published()
    events = [
        RuntimeEvent(kind="text", text="Saved https://bot:hun", detail={"stage": "builder"}),
        RuntimeEvent(kind="text", text="ter2@hooks.example/v1?key=sk-1#frag for you.", detail={}),
    ]
    if ending == "failed":
        events.append(
            RuntimeEvent(kind="done", detail={"outcome": "failed", "error": f"provider said {_SECRET_URL}"})
        )
    if ending == "interrupted":

        async def interrupted(self, turn, *, command_sequence):
            await turn
            return {"kind": "interrupt", "message_id": "m-4", "sequence": 4}

        monkeypatch.setattr(HostedChatRuntime, "_turn_until_interrupted", interrupted)
    runtime.conversation = _Saying(tmp_path, events)

    _turn(runtime, {"content": "save it"})

    assert _leaks(client.events) == []
    assert "".join(_deltas(client)) == f"Saved {_SEEN} for you."
    expected = {
        "success": f"Saved {_SEEN} for you.",
        "interrupted": f"Saved {_SEEN} for you.",
        "failed": f"I couldn't complete that turn: provider said {_SEEN}",
    }[ending]
    assert _reply(client) == expected


def test_a_question_the_model_asks_loses_url_credentials(tmp_path, monkeypatch):
    client = BuilderClient()
    runtime = _runtime(tmp_path, client, monkeypatch)
    runtime.stopping.set()
    question = f"Should the hook stay {_SECRET_URL} ?"
    options = [{"label": "keep", "description": f"post to {_SECRET_URL}"}, "drop it"]

    asyncio.run(runtime._ask("AskUserQuestion", {"question": question, "options": options}, None))

    asked = next(one for one in client.events if one["kind"] == "question_requested")
    assert asked["payload"] == {
        "prompt": f"Should the hook stay {_SEEN} ?",
        "options": [f"keep: post to {_SEEN}", "drop it"],
    }
    # The file a resumed turn matches against keeps the question as asked.
    pending = json.loads((tmp_path / ".futureagi-pending-question.json").read_text())
    assert pending["question"] == question


def test_the_authoring_drain_sends_its_reply_cleaned(monkeypatch):
    from fi.alk.harness import cli

    class DrainClient:
        command_watermark = 0

        def __init__(self):
            self.events: list[dict] = []

        async def commands(self):
            return [{"sequence": 1, "message_id": "c-1", "payload": {"content": "where?"}}]

        async def emit(self, kind, **kwargs):
            self.events.append({"kind": kind, **kwargs})

    class Stage:
        async def say(self, content, on_event):
            on_event(RuntimeEvent(kind="text", text=f"It posts to {_SECRET_URL} today."))

    client = DrainClient()
    monkeypatch.delenv("ALK_FOREGROUND_COORDINATOR", raising=False)
    monkeypatch.setattr(cli, "_AUTHORING_CLIENT", client)

    asyncio.run(cli._drain_authoring_commands(Stage()))

    reply = next(one for one in client.events if one["kind"] == "assistant_message")
    assert reply["payload"]["text"] == f"It posts to {_SEEN} today."
    assert _leaks(client.events) == []


# -- The holdback on its own: bounded, and nothing of a URL's credentials let out --------------------


def _stream(text: str, size: int):
    from fi.alk.harness.hosted_chat_entrypoint import _DeltaCleaner

    cleaner = _DeltaCleaner()
    out: list[str] = []
    most = 0
    for start in range(0, len(text), size):
        out.append(cleaner.feed(text[start : start + size]))
        most = max(most, len(cleaner.held))
    out.append(cleaner.flush())
    return "".join(out), most


def test_a_long_run_with_no_space_is_shed_without_its_credentials():
    from fi.alk.harness.hosted_chat_entrypoint import _HOLD_HARD
    from fi.alk.providers.agent import _redact

    text = "x" * 50_000 + _SECRET_URL + "y" * 50_000 + " and after."
    assert len(text) > 100_000

    out, most = _stream(text, 7)

    assert most <= _HOLD_HARD
    assert "hunter2" not in out and "sk-1" not in out and "bot:" not in out
    # The query owns the rest of its token, so the ys go with it, as cleaning the whole drops them.
    assert out == _redact(text) == "x" * 50_000 + _SEEN + " and after."


def test_a_url_longer_than_the_hard_cap_is_sent_as_redacted():
    from fi.alk.harness.hosted_chat_entrypoint import _HOLD_HARD

    text = "Before https://h.example/" + "p" * _HOLD_HARD + "?key=sk-1&pw=hunter2 after."

    out, most = _stream(text, 100)

    assert most <= _HOLD_HARD
    assert out == "Before [redacted] after."


def test_prose_around_a_streamed_url_is_kept():
    from fi.alk.providers.agent import _redact

    text = "Read the docs at https://u:hunter2@docs.example/a?x=sk-1 then\tcall us.\n"

    out, _most = _stream(text, 3)

    assert out == _redact(text) == "Read the docs at https://docs.example/a then\tcall us.\n"


def test_a_message_that_is_one_url_broken_by_a_line_break_is_cleaned_whole():
    # The cleaner joins a value that is one URL broken by a line break, so no cut is made there.
    out, _most = _stream("https://bot:hun\nter2@hooks.example/v1?key=sk-1", 5)

    assert out == _SEEN


def test_a_scheme_split_at_its_colon_is_held_over_a_shed():
    from fi.alk.harness.hosted_chat_entrypoint import _DeltaCleaner

    cleaner = _DeltaCleaner()
    # Past the soft bound with no URL start, so it is shed, all but the ":".
    out = cleaner.feed("z" * 5_000 + "https:")
    out += cleaner.feed("//bot:hunter2@hooks.example/v1 done") + cleaner.flush()

    assert out == "z" * 5_000 + "https://hooks.example/v1 done"


def test_a_shed_inside_a_query_drops_the_rest_of_the_token():
    text = "see https://h.example/cb?a=1&next=https://x.example/y&token=sk-1" + "z" * 5_000 + " ok"

    out, _most = _stream(text, 9)

    assert out == "see https://h.example/cb ok"


# -- Change review r2, coordinator items: cuts at any whitespace, and nothing lost past the bound ----


@pytest.mark.parametrize("gap", ["\t", "\n"], ids=["tab", "line_break"])
def test_a_tab_or_a_line_break_releases_the_held_text(gap):
    from fi.alk.harness.hosted_chat_entrypoint import _DeltaCleaner

    cleaner = _DeltaCleaner()

    out = cleaner.feed(f"See https://bot:hunter2@hooks.example/v1?key=sk-1{gap}next")

    assert out == f"See {_SEEN}{gap}"
    assert cleaner.held == "next"


def test_a_message_with_no_space_is_cut_at_a_line_break_once_its_opening_is_prose():
    from fi.alk.harness.hosted_chat_entrypoint import _DeltaCleaner

    cleaner = _DeltaCleaner()

    out = cleaner.feed(f"Steps:\n1.{_SECRET_URL}\nnext")

    assert out == f"Steps:\n1.{_SEEN}\n"
    assert cleaner.held == "next"


def test_a_line_break_after_a_streamed_url_is_kept():
    from fi.alk.harness.hosted_chat_entrypoint import _DeltaCleaner
    from fi.alk.providers.agent import _redact

    pieces = ["Read\n", "https://u:hunter2@docs.example/a\n", "ok"]

    cleaner = _DeltaCleaner()
    out = "".join(cleaner.feed(piece) for piece in pieces) + cleaner.flush()

    assert out == _redact("".join(pieces)) == "Read\nhttps://docs.example/a\nok"


@pytest.mark.parametrize(
    "text",
    [
        "Start https://u:hunter2@h.example/" + "p" * 5_000 + "?key=sk-1" + "q" * 100 + " and the rest.",
        "Start " + "x" * 5_000 + "https://u:hunter2@h.example/path and the rest.",
    ],
    ids=["with_a_query", "after_a_long_word"],
)
def test_past_the_soft_bound_a_held_url_is_sent_cleaned_and_nothing_else_is_lost(text):
    """What is shed is the text cleaned, as cleaning the whole would give: the host and path go
    out, only the password and query are lost, and the words after the URL are kept."""
    from fi.alk.providers.agent import _redact

    out, _most = _stream(text, 50)

    assert out == _redact(text)
    assert "hunter2" not in out and "sk-1" not in out
    assert "h.example/" in out and out.endswith(" and the rest.")


# -- Change review r3, B-H1 and A-M1/M2: a message that may be one URL broken by a line break ---
#
# The cleaner joins a value that begins with a scheme and :// and has no whitespace but tabs and
# line breaks. The stored reply is the model's text stripped, so the stream must never send what
# cleaning that stripped whole drops, however it is split.

_PAD = "https://docs.example/" + "a" * 5_000
_ONE_URL_SHAPES = {
    # B-H1: past the soft bound, the kept text starts at a URL start that is not a letter.
    "digit_dot_start_tab_in_password": _PAD + "/1.https://bot:hun\tter2@hooks.example/v1?key=sk-1",
    "digit_dot_start_break_before_query": (
        _PAD + "/1.https://bot:hunter2@hooks.example/v1\n?key=sk-1"
    ),
    "schemeless_start_break_in_password": _PAD + "/://bot:hun\nter2@hooks.example/v1?key=sk-1",
    "dash_start_break_before_userinfo": _PAD + "/-https://\nbot:hunter2@hooks.example/v1",
    # A-M1, shape 2: whitespace before the first character and after the last.
    "leading_line_breaks": "\n\nhttps://bot:hun\nter2@hooks.example/v1\n?key=sk-1",
    "leading_space": " \thttps://bot:hun\nter2@hooks.example/v1?key=sk-1",
    "trailing_spaces": "x://bot:PW1@localho\tst:443/#FS1  ",
    "trailing_space_after_a_query": "https://bot:hun\nter2@hooks.example/v1?key=sk-1 \n",
    # A-M1, shape 3: an opening run of scheme letters longer than the soft bound.
    "long_scheme_run": (
        "a" * 4_097 + "https://U:PW2@hooks.exampl\te/x.json?key=QS1/获取数据x://y"
    ),
    "long_digit_led_run": "x." * 3_000 + "x://10.\t0.0.1/a/b?key=sk-1",
    # A held text that starts at its :// after a shed, and grows past the bound before its query.
    "schemeless_held_past_the_bound": (
        "a" * 4_097 + "://bot:hun\tter2@hooks.example/" + "p" * 4_200 + "?key=sk-1"
    ),
    # Round 2's W1 case, for the record.
    "one_url_broken_by_a_line_break": "https://bot:hun\nter2@hooks.example/v1?key=sk-1",
    # Fix check, B-M2: the spaced shed of a held lone URL must clean what it lets out.
    "lone_url_shed_at_a_space": "https://bot:hun\nter2@h.example/" + "p" * 4_200 + " ",
    # Fix check, B-M3: dropping a held query ends only at a space while prose isn't known.
    "dropped_query_runs_past_a_line_break": "https://h.example/" + "p" * 4_200 + "?k=v\nQS9tail",
}
_ONE_URL_SECRETS = (
    "hunter2", "hun\t", "hun\n", "ter2", "sk-1", "key=", "bot:", "PW1", "PW2", "FS1", "QS1",
    "QS9",
)


@pytest.mark.parametrize(
    "size", [None, 1, 2, 3, 7, 50], ids=lambda size: f"size_{size or 'whole'}"
)
@pytest.mark.parametrize("name", list(_ONE_URL_SHAPES))
def test_a_message_that_may_be_one_url_streams_as_its_stripped_whole_is_cleaned(name, size):
    from fi.alk.providers.agent import _redact

    text = _ONE_URL_SHAPES[name]

    out, _most = _stream(text, size or len(text))

    reply = _redact(text.strip())
    assert [secret for secret in _ONE_URL_SECRETS if secret in out] == []
    assert out.strip() == reply


@pytest.mark.parametrize(
    "text",
    [
        # A1: a shed of a run holding two URL starts, the first with userinfo and no query.
        "Mirror at https://bot:hunter2@hooks.example/"
        + "a" * 5_000
        + "https://cdn.example/x then more",
        # A4: the shed with no URL start keeps a trailing ":/".
        "Blob " + "b" * 4_100 + "https://bot:hunter2@hooks.example/v1 then more",
    ],
    ids=["two_starts_in_one_shed", "scheme_tail_held_over_a_shed"],
)
@pytest.mark.parametrize("split", ["size_7", "after_the_scheme_tail"])
def test_each_shed_sends_what_cleaning_the_whole_sends(text, split):
    """Change review r3, A-M2: each must equal the whole, so a one-token plant in _shed fails."""
    from fi.alk.harness.hosted_chat_entrypoint import _DeltaCleaner
    from fi.alk.providers.agent import _redact

    if split == "size_7":
        out, _most = _stream(text, 7)
    else:
        cut = text.rindex("https:/") + len("https:/")
        cleaner = _DeltaCleaner()
        out = cleaner.feed(text[:cut]) + cleaner.feed(text[cut:]) + cleaner.flush()

    assert "hunter2" not in out and "bot:" not in out
    assert out == _redact(text)


def test_a_shed_splits_a_run_where_cleaning_the_whole_splits_it():
    """Each URL starts at its scheme's first letter, as _redact_token starts it, so a digit or
    dot before the letter stays with the URL before (here, as part of its port)."""
    from fi.alk.providers.agent import _redact

    text = "See https://h.example:80" + "1.ftp://files.example/" + "p" * 4_200 + " then"

    out, _most = _stream(text, 7)

    assert out == _redact(text) == "See https://h.example" + "ftp://files.example/" + "p" * 4_200 + " then"


def test_a_shed_finds_a_query_only_after_the_first_url_start():
    """A ? before the URL is not its query, so the shed keeps the URL and the rest of the token
    (reviewer A's plant A2 searched from the token's start, and dropped them)."""
    from fi.alk.providers.agent import _redact

    text = "Ask q?" + "/" * 100 + "https://h.example/" + "p" * 4_200 + " then"

    out, _most = _stream(text, 7)

    assert out == _redact(text) == text


def test_a_space_after_a_long_url_ends_its_token_before_prose_is_known():
    """A space with nothing after it yet doesn't make the reply prose, but nothing after it can
    join the token before it, so a shed there must not drop the next word."""
    from fi.alk.harness.hosted_chat_entrypoint import _DeltaCleaner
    from fi.alk.providers.agent import _redact

    pieces = ["https://bot:hunter2@h.example/" + "p" * 4_200 + "?key=sk-1 ", "then more"]

    cleaner = _DeltaCleaner()
    out = "".join(cleaner.feed(piece) for piece in pieces) + cleaner.flush()

    assert out == _redact("".join(pieces)) == "https://h.example/" + "p" * 4_200 + " then more"


def test_text_held_before_the_reply_is_known_to_be_prose_is_cut_with_it():
    """What was held while the reply might be one URL keeps its line breaks once it is prose."""
    from fi.alk.harness.hosted_chat_entrypoint import _DeltaCleaner
    from fi.alk.providers.agent import _redact

    # The long run comes in a delta of its own, so it is held past the soft bound with the text
    # before it, and shed.
    pieces = ["https://h.example/a\n1.https://h.example/b\n ", "中" * 5_000, " end"]

    cleaner = _DeltaCleaner()
    out = "".join(cleaner.feed(piece) for piece in pieces) + cleaner.flush()

    assert out == _redact("".join(pieces)) == "".join(pieces)


class _SayingAndWriting(_Saying):
    """Says its pieces and leaves one scenario unsaved, so the reply gains the save note."""

    async def say(self, message, on_event=None):
        (self.workspace / "scenarios" / "late_driver").mkdir(parents=True)
        (self.workspace / "scenarios" / "late_driver" / "scenario.json").write_text("{}")
        await super().say(message, on_event)


_BROKEN_URL_PIECES = ["https://bot:hun", "\nter2@hooks.example/v1", "?key=sk-1"]


def _texts(pieces: list[str], stage: str = "builder") -> list[RuntimeEvent]:
    return [RuntimeEvent(kind="text", text=piece, detail={"stage": stage}) for piece in pieces]


def test_the_reply_is_cleaned_before_the_save_note_and_the_health_lines_are_added(
    tmp_path, monkeypatch
):
    """Change review r3, A-M1 shape 1: notes added first made a one-URL reply prose."""
    client = BuilderClient()
    runtime = _runtime(tmp_path, client, monkeypatch)
    runtime._mint_published()
    monkeypatch.setattr("fi.alk.harness.bundle_author_v2.reseal_scenarios", lambda root: None)
    runtime.conversation = _SayingAndWriting(tmp_path, _texts(_BROKEN_URL_PIECES))
    runtime._last_health = f"The hook check failed for {_SECRET_URL}"

    _turn(runtime, {"content": "save it"})

    assert _leaks(client.events) == []
    assert "".join(_deltas(client)) == _SEEN
    assert _reply(client) == (
        f"{_SEEN}\n\nPut under Unsaved changes: added #41 late_driver. With them the suite has 41 scenarios. Validate, then Save to keep them as a new version."
        f"\n\nStill open from the last health check (1): The hook check failed for {_SEEN}"
    )


def test_the_save_note_is_cleaned_on_its_own(tmp_path, monkeypatch):
    class NamingClient(BuilderClient):
        async def publish(self, digest):
            result = await super().publish(digest)
            result["added"] = [{"number": 41, "name": f"posts to {_SECRET_URL}"}]
            return result

    client = NamingClient()
    runtime = _runtime(tmp_path, client, monkeypatch)
    runtime._mint_published()
    monkeypatch.setattr("fi.alk.harness.bundle_author_v2.reseal_scenarios", lambda root: None)
    runtime.conversation = _SayingAndWriting(tmp_path, _texts(["Added it."]))

    _turn(runtime, {"content": "save it"})

    assert _leaks(client.events) == []
    # The full stop after #frag is part of the fragment, so it goes too.
    assert _reply(client) == (
        f"Added it.\n\nPut under Unsaved changes: added #41 posts to {_SEEN} With them the suite has 41 scenarios. "
        "Validate, then Save to keep them as a new version."
    )


def test_a_failed_reseal_sends_the_reply_cleaned_before_its_note(tmp_path, monkeypatch):
    client = BuilderClient()
    runtime = _runtime(tmp_path, client, monkeypatch)
    runtime._mint_published()

    def fails(root):
        raise RuntimeError("seed import failed")

    monkeypatch.setattr("fi.alk.harness.bundle_author_v2.reseal_scenarios", fails)
    runtime.conversation = _SayingAndWriting(tmp_path, _texts(_BROKEN_URL_PIECES))

    _turn(runtime, {"content": "save it"})

    reply = next(e for e in client.events if e["kind"] == "assistant_message")
    assert _leaks(client.events) == []
    # The change stays in the chat's working copy as a draft and the turn completes.
    assert "error" not in reply["payload"]
    assert reply["payload"]["text"].startswith(f"{_SEEN}\n\nThese changes stay in this chat's working copy and are NOT under")


@pytest.mark.parametrize(
    ("error", "shown"),
    [
        ("https://bot:hun\nter2@hooks.example/v1?key=sk-1", _SEEN),
        # Cut first at 400, the password 4242 would be kept as the address's port.
        ("x" * 383 + " https://bot:4242@hooks.example/v1", ("x" * 383 + " " + _SEEN)[:400]),
        # Fix check B-M1: whitespace around a lone line-broken URL is stripped before cleaning.
        ("\n\nhttps://bot:hun\nter2@hooks.example/v1\n?key=sk-1 \n", _SEEN),
    ],
    ids=[
        "one_url_broken_by_a_line_break",
        "cut_right_after_a_numeric_password",
        "whitespace_around_one_line_broken_url",
    ],
)
def test_a_failed_stage_cleans_its_detail_whole_before_cutting_it(
    tmp_path, monkeypatch, error, shown
):
    """Change review r3, A-M1 and round 2's L2: the detail is cleaned before the prefix and cut."""
    client = BuilderClient()
    runtime = _runtime(tmp_path, client, monkeypatch)
    runtime._mint_published()
    events = [RuntimeEvent(kind="done", detail={"outcome": "failed", "error": error})]
    runtime.conversation = _Saying(tmp_path, events)

    _turn(runtime, {"content": "go"})

    reply = next(e for e in client.events if e["kind"] == "assistant_message")
    assert reply["payload"]["text"] == f"I couldn't complete that turn: {shown}"
    assert "4242" not in reply["payload"]["text"] and _leaks(client.events) == []


@pytest.mark.parametrize("ending", ["success", "interrupted"])
def test_whitespace_around_a_one_url_reply_leaves_the_stream_as_clean_as_the_reply(
    tmp_path, monkeypatch, ending
):
    """Change review r3, A-M1 shape 2: the reply is stripped, so the stream is read as it is.
    Fix check B-M4: the interrupted ending strips its reply too."""
    client = BuilderClient()
    runtime = _runtime(tmp_path, client, monkeypatch)
    runtime._mint_published()
    pieces = ["\n\nhttps://bot:hun", "\nter2@hooks.example/v1", "\n?key=sk-1", " \n"]
    if ending == "interrupted":

        async def interrupted(self, turn, *, command_sequence):
            await turn
            return {"kind": "interrupt", "message_id": "m-4", "sequence": 4}

        monkeypatch.setattr(HostedChatRuntime, "_turn_until_interrupted", interrupted)
    runtime.conversation = _Saying(tmp_path, _texts(pieces))

    _turn(runtime, {"content": "go"})

    assert _leaks(client.events) == []
    assert "".join(_deltas(client)).strip() == _reply(client) == _SEEN


def _fuzzed_message(rng) -> tuple[str, list[str]]:
    secrets: list[str] = []

    def secret(kind: str) -> str:
        value = f"{kind}{rng.randrange(10**6, 10**7)}Z"
        secrets.append(value)
        return value

    def url() -> str:
        scheme = rng.choice(["https", "x", "postgres", "1.https", "-https", "", "${S}", "a.b-c"])
        parts = [scheme, "://"]
        if rng.random() < 0.7:
            parts.append(f"{rng.choice(['bot', secret('UU')])}:{secret('PW')}@")
        parts.append(rng.choice(["hooks.example", "h", "[::1]", "10.0.0.1"]))
        parts.append(rng.choice(["", "/", "/v1", "/a/b"]))
        if rng.random() < 0.5:
            parts.append(f"?key={secret('QS')}")
        if rng.random() < 0.2:
            parts.append(f"#{secret('FS')}")
        text = "".join(parts)
        if rng.random() < 0.5:
            at = rng.randrange(1, len(text))
            text = text[:at] + rng.choice(["\n", "\t", "\r\n"]) + text[at:]
        return text

    pieces = [rng.choice(["", "", "\n", " ", "\t\n"])]
    if rng.random() < 0.15:
        # An opening past the soft bound with no space, to reach every shed.
        pieces.append(rng.choice(["a", "x.", "/a", "a\n"]) * rng.randrange(2_100, 2_600))
    for _ in range(rng.randrange(1, 6)):
        word = rng.choice(["see", "/", "-", "1.", "://", ","])
        pieces.append(url() if rng.random() < 0.6 else word)
        if rng.random() < 0.3:
            pieces.append(rng.choice([" ", "\n", "\t", "\xa0"]))
    pieces.append(rng.choice(["", "", " ", "\n", "  \n"]))
    return "".join(pieces), secrets


def _random_pieces(text: str, rng) -> list[str]:
    cuts = set(rng.sample(range(1, len(text)), min(len(text) - 1, rng.randrange(0, 20))))
    cuts |= {
        at + rng.randrange(2)
        for at, char in enumerate(text)
        if char in ":@?#\n\t" and rng.random() < 0.5
    }
    cuts = sorted(at for at in cuts if 0 < at < len(text))
    return [text[start:end] for start, end in zip([0, *cuts], [*cuts, len(text)]) if start < end]


def test_random_splits_never_send_a_credential_the_stripped_whole_drops():
    """Change review r3: a bounded random-split fuzz. Whatever the split, no secret leaves the
    stream unless cleaning the stripped whole keeps it too (case aside: the whole lowers a
    scheme that a shed already let out)."""
    import random

    from fi.alk.harness.hosted_chat_entrypoint import _DeltaCleaner
    from fi.alk.providers.agent import _redact

    rng = random.Random(9491)
    found: list[tuple[str, list[str]]] = []
    for _ in range(600):
        text, secrets = _fuzzed_message(rng)
        if not text.strip():
            continue
        cleaner = _DeltaCleaner()
        out = "".join(cleaner.feed(piece) for piece in _random_pieces(text, rng)) + cleaner.flush()
        whole = _redact(text.strip()).lower()
        shown = out.lower()
        leaked = [one for one in secrets if one.lower() in shown and one.lower() not in whole]
        if leaked:
            found.append((text, leaked))
    assert found == []


# -- TH-9500: the hold rule for secrets matched across whitespace (plan v1.1, C1-C4) --------------
# Every key-shaped value is fake. The cases are the design reviewers' lists, copied as data.

_GH = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
_SKP = "sk-proj-" + "FAKEfake0123456789abcdefFAKEfake0123456789ab"
_AK = "AKIA" + "FAKEFAKE12345678"
_XB = "xoxb-12345678901-12345678901-" + "FAKEfakeFAKEfakeFAKEfake"
_SLACK = "https://hooks.slack.com/services/" + "T00FAKE00/B00FAKE00/" + "FAKEfakeFAKEfakeFAKEfake"
_TG = "https://api.telegram.org/bot123456789:AAFAKEfakeFAKEfakeFAKEfakeFAKEfake_x/sendMessage"
_JWT = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJmYWtlIn0.FAKEsigFAKEsig"
_PEM = "-----BEGIN RSA PRIVATE KEY-----\nMIIEFAKEFAKEFAKE\nABCDEFFAKE==\n-----END RSA PRIVATE KEY-----"
# Round 1's cases (r1cases.py) and the addendum's three: round 2's 1,919 stream splits.
_ROUND1 = {
    "page: ws in password": "https://bot:hun ter2@h/v1",
    "page: lb in password": "see https://bot:hun\n    ter2@h/v1 is the hook",
    "page: tab in password": "see https://bot:hun\tter2@h/v1 is the hook",
    "page: query next line": "see https://u:pw@h/x\n  ?key=sk-1 and more",
    "page: ?# in password": "https://bot:8812#x@db/",
    "page: / in password": "https://bot:pa/ss@db",
    "page: :// in password": "https://bot:pa://ss@db",
    "bare ghp prose": f"Use {_GH} to push.",
    "bare sk-proj prose": f"key is {_SKP}.",
    "bare AKIA quoted": f'aws="{_AK}"',
    "bare xoxb json": f'{{"t": "{_XB}"}}',
    "slack hook": f"Post to {_SLACK} daily",
    "telegram": f"Call {_TG} now",
    "jwt prose": f"Bearer {_JWT}",
    "pem": f"key:\n{_PEM}\nend",
    "pem header only": "-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXktdjEAAAAAFAKE\n(truncated)",
    "assign pw": "password=hunter22",
    "assign spaced": "token: s3cr3tvalue99",
    "tab query": "see https://h/x\t?key=sk-1 more",
    "mid-query break": "see https://h/x?a=1&\n    key=sk-1 more",
    "break before ? no indent": "see https://h/x\n?key=sk-1 more",
    "nbsp query": "see https://h/x\xa0?key=sk-1 more",
    "nbsp password": "https://bot:hun\xa0ter2@h/v1",
    "H port+email": "Run at http://localhost:3000 and email support@acme.com",
    "H query email": "https://host:8080/path?email=a@b.com",
    "H npm scoped": "Install from https://registry.npmjs.org:443/@babel/core today",
    "H medium": "Read https://medium.com/@user for more",
    "H port then mention": "Open http://localhost:8080 and ping @oncall in Slack",
    "H md amp": "See https://docs.x.com/a\n&copy=2024 Acme",
    "H password required": "password: required",
    "H token expires": "the token: expires hourly",
    "H secret never": "secret: never tell anyone",
    "H env": 'api_key=os.environ["OPENAI_API_KEY"]',
    "H env placeholder": "Send the token: ${SLACK_BOT_TOKEN} in the header",
    "H commit": "Fixed in 1ac329e16b0f2c9a8e7d6c5b4a3f2e1d0c9b8a7f",
    "H uuid": "order 123e4567-e89b-12d3-a456-426614174000",
    "H b64img": "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==",
    "H order": "Order ID ORD-2024-000123 and SKU AKIAMODEL",
    "H token count": "max_tokens: 4096 and token=streaming",
    "a1": 'config "password": "Zq8wYv3Lp9" ok',
    "a3": "use https://bot:hun ter2@h/v1 now",
    "a4": f"key:\n{_PEM}\nend",
}
# The design page's chat-test list, each with trailing text.
_RUN = "/".join(["a" * 50] * 90)
_CHAT_CASES = {
    "ghp in a long run": '{"x":"'
    + _RUN[:3000]
    + '","t":"'
    + _GH
    + '","y":"'
    + _RUN[:2000]
    + '"} done now',
    "named value at its ': '": 'config "password": "Zq8wYv3Lp9" ok then more',
    "rule 1 at its space": "use https://bot:hun ter2@h/v1 now and later",
    "rule 1 at a break + 4": "see https://bot:hun\n    ter2@h/v1 is the hook",
    "block": f"key:\n{_PEM}\nend of message here",
    "block in YAML": f"tls:\n  key: |\n    {_PEM.replace(chr(10), chr(10) + '    ')}\n  ok: true",
    "block CRLF": f"Here:\r\n{_PEM.replace(chr(10), chr(13) + chr(10))}\r\nKeep it safe.",
    "block encrypted": "Here:\n-----BEGIN RSA PRIVATE KEY-----\nProc-Type: 4,ENCRYPTED\nDEK-Info: "
    "AES-128-CBC,3F17F5316E2BAC89\n\nMIIEFAKEQUJDREVG\n-----END RSA PRIVATE KEY-----\nKeep it.",
    "block one line": "Use this: -----BEGIN RSA PRIVATE KEY----- MIIEFAKEQUJDREVG "
    "-----END RSA PRIVATE KEY----- then restart",
    "login query": "Login at https://h.example/login?user=bob&password=Sunshine then stop",
    "oauth code": "POST https://oauth2.googleapis.com/token?code=4/0AXfakeFAKEcode123&grant_type=x and wait",
    "telegram path": f"Call {_TG}?chat_id=1 now please",
    "a URL holding a name and a prefix": "Open https://h.example/cb/token?ref=sk-not-a-key&session=Qm9vZmFrZQ then go",
    "rule 2 on the next line": "see https://h/x?a=1\n&token=Sunshine and more",
    "named md label": "- **Password:** Zq8wYv3Lp9 then go on",
    "named camel json": '{"clientSecret": "Zq8wYv3Lp9Kd2xT", "x": 1} done now',
    "named env pass": "DB_PASS=Zq8wYv3Lp9\nSMTP_PASS=hunter22x9\nok",
    "named 16 spaces": 'admin = "x"\npassword                = "Zq8wYv3Lp9" ok',
    "named kebab": "cloud.aws.credentials.secret-key: Zq8wYv3Lp9Kd2xT ok",
    "named quoted with spaces": 'cfg "password": "correct horse battery 9" ok more',
    "named break + 4": "password:\n   Zq8wYv3Lp9 ok",
    "escaped sk-proj in a repr": "got " + repr("key below\n" + _SKP) + " back",
    "escaped ghp in JSON": 'then {"text": "a\\t' + _GH + '"} done',
    "escaped password in a repr": "got " + repr("ok\npassword=hunter22x9") + " back",
    "escaped pem with no END in JSON": 'body {"key": "-----BEGIN RSA PRIVATE KEY-----\\nMIIEFAKEQUJDREVG\\nABCDEFFAKE=="} ok',
    "bare // at its colon": "run --db //admin:Xk9Qp2Zr8@db.example.com/app now and more",
    "bare // broken by a space": "use //bot:hun ter2@h.io/v1 now and later",
    "bare // after (": "see (//admin:Xk9Qp2Zr8@db.example.com/app) now and more",
    "bare // with an @ in the password": "use //admin:P@ss9Xk9Qp@db.example.com/app now and more",
    "header Token scheme": "send Authorization: Token Tk4fR9xQ2mZ7vB3nL8wY5cH1jD6sA0pE now",
    "header bare uuid": 'then {"Authorization": "3f6a8c2e-1b4d-4e5f-9a7b-0c1d2e3f4a5b"} ok',
    "escaped u000a key": "got a\\u000a" + _SKP + " back",
    "nested JSON named value": 'got {"content": "{\\"password\\": \\"correct horse 9 battery\\"}"} back',
    "curl -u at its space": "run curl -s -u admin:Xk9Qp2Zr8wq https://h/v1 now",
    "--password at its space": "then mysql --password Xk9Qp2Zr8wq db ok",
    "host:port userinfo": "set host: admin:Xk9Qp2Zr8@db.example.com:5432 for now",
    "three runs in a password": "see https://bot:hun ter 2@h/v1 now and later on",
    "wide run in a password": "see https://bot:hun     ter2@h/v1 now and later on",
    "blank line in a password": "see https://bot:hun\n\n  ter2@h/v1 now and later",
    "fragment after an address": "see https://x.com/a #ops&token=Zq8wYv3Lp9Kd now and later",
    "quoted --password with a space": 'then mysql --password "Xk9 Qp2Zr8wq" db ok',
    "curl -u 390 characters on": "curl " + "a " * 192 + "-u admin:Xk9Qp2Zr8wq https://h/v1 now",
    "CRLF blank line in a password": "see https://bot:hun\r\n\r\n  ter2@h/v1 now and later",
    "Token then an escaped break": 'send {"Authorization": "Token\\u000aTk4fR9xQ2mZ7vB3nL8wY5cH1jD6sA0pE"} now',
    "Bearer then \\x0a": 'send {"Authorization": "Bearer\\x0a3f6a8c2e-1b4d-4e5f-9a7b-0c1d2e3f4a5b"} now',
    "Go header Set": 'then req.Header.Set("Authorization", "Token Tk4fR9xQ2mZ7vB3nL8wY5cH1jD6sA0pE") ok',
    "host:port IPv6": "set host: admin:Xk9Qp2Zr8@[::1]:5432 for now",
    "host:port Go DSN": "set DSN=root:Xk9Qp2Zr8@tcp(db.example.com:3306)/app for now",
    "bare // after <": "see <code>//a:Xk9Qp2Zr8wq@h.io/x</code> now and later",
    "curl -u continued": "run curl -s \\\n  -u admin:Xk9Qp2Zr8wq \\\n  https://h/v1 now",
    "mysql -p": "then mysql -uroot -pXk9Qp2Zr8wq db ok",
    "redis-cli -a": "then redis-cli -a Xk9Qp2Zr8wq ping ok",
    "sqlplus": "then sqlplus admin/Xk9Qp2Zr8wq@db.example.com/app ok",
    "URL broken after =": "see https://h/x?token=\nXk9Qp2Zr8wqLm7 more and later",
    "URL broken in a name": "see https://h/x?a=1&api_ke\ny=Xk9Qp2Zr8wqLm7 more and later",
    "escaped \\U before a key": "got a\\U0001f511" + _GH + " back",
    "bearer at its space": "run curl -H 'Authorization: Bearer 3f6a8c2e-1b4d-4e5f-9a7b-0c1d2e3f4a5b' now",
    "basic at its space": 'then {"Authorization": "Basic dXNlcjpGQUtFZmFrZTAxMjM0NTY3ODk="} ok',
    "conn string": "Use DefaultEndpointsProtocol=https;AccountName=acct;AccountKey=FAKEazureFAKEkey0123"
    "456789abcdef==;EndpointSuffix=core.windows.net then go",
    "azure key, spaced": "set AZURE_KEY = "
    + ("FAKEazureFAKEkey0123456789abcdefFAKE+/" * 3)[:86]
    + "== ok",
}
_PLANTED = [
    "3f6a8c2e-1b4d",
    "Xk9Qp2Zr8wq",
    "Xk9Qp2Zr8",
    "Xk9Qp2Zr8wqLm7",
    "ter 2",
    "correct horse 9",
    "Tk4fR9xQ2mZ7",
    "ss9Xk9Qp",
    "Xk9Qp2Zr8",
    "dXNlcjpGQUtFZmFrZTAx",
    "hun ter2",
    "ter2@",
    "hunter22",
    "Zq8wYv3Lp9",
    "s3cr3tvalue99",
    "MIIEFAKE",
    "ABCDEFFAKE",
    _GH,
    _SKP,
    "battery 9",
    "FAKEazureFAKEkey0123",
    "Sunshine",
    "4/0AXfake",
    "Qm9vZmFrZQ",
    "AAFAKEfake",
    "key=sk-1",
    "FAKEfakeFAKEfakeFAKEfake",
    "FAKEsigFAKEsig",
    "QUJDREVG",
]


def _events_of(deltas: list[str]) -> list[str]:
    from fi.alk.harness.hosted_chat_entrypoint import _DeltaCleaner

    cleaner = _DeltaCleaner()
    events = [cleaner.feed(delta) for delta in deltas]
    events.append(cleaner.flush())
    return [event for event in events if event]


def _removed_fragments(text: str, whole: str) -> set[str]:
    """k1_stream's frags(): 6-character fragments of what the whole clean removes, less any
    that also occur in what it keeps (r4 L8)."""
    import difflib

    matcher = difflib.SequenceMatcher(None, text, whole, autojunk=False)
    removed = [
        text[start:end]
        for op, start, end, _, _ in matcher.get_opcodes()
        if op in ("delete", "replace") and len(text[start:end].strip()) >= 6
    ]
    fragments = {
        piece[at : at + 6] for piece in removed for at in range(len(piece) - 5)
    }
    return {fragment for fragment in fragments if fragment not in whole}


def _split_problems(text: str, splits: list[list[str]]) -> list[str]:
    """C1's three checks, for each way of splitting `text` into deltas: the joined events equal
    one whole clean; no 6-character fragment of a removed string is in any event; no planted
    secret the whole clean drops is in the joined events."""
    from fi.alk.providers.agent import _redact

    whole = _redact(text)
    fragments = _removed_fragments(text, whole)
    problems = []
    for deltas in splits:
        events = _events_of(deltas)
        joined = "".join(events)
        if joined != whole:
            problems.append(f"unequal at {[len(d) for d in deltas][:3]}")
        elif any(
            event[at : at + 6] in fragments
            for event in events
            for at in range(len(event) - 5)
        ):
            problems.append(f"a fragment at {[len(d) for d in deltas][:3]}")
        elif any(
            secret in text and secret not in whole and secret in joined
            for secret in _PLANTED
        ):
            problems.append(f"a planted secret at {[len(d) for d in deltas][:3]}")
    return problems


def _every_split(text: str) -> list[list[str]]:
    return [[text[:at], text[at:]] for at in range(1, len(text))] + [list(text)]


def test_round_twos_1919_stream_splits_each_equal_one_whole_clean() -> None:
    """C2 (W3): round 1's cases and the addendum's, every two-way split and char by char."""
    splits = {name: _every_split(text) for name, text in _ROUND1.items()}
    assert sum(len(each) for each in splits.values()) == 1919

    problems = {
        name: _split_problems(_ROUND1[name], each) for name, each in splits.items()
    }

    assert {name: found[:3] for name, found in problems.items() if found} == {}


@pytest.mark.parametrize("name", list(_CHAT_CASES))
def test_each_chat_case_split_at_every_offset_equals_one_whole_clean(name: str) -> None:
    """C1: every offset (sampled in the long run), and 1-, 3- and 7-character deltas."""
    text = _CHAT_CASES[name]
    offsets = range(1, len(text)) if len(text) < 2000 else range(1, len(text), 7)
    splits = [[text[:at], text[at:]] for at in offsets]
    splits += [
        [text[at : at + size] for at in range(0, len(text), size)] for size in (1, 3, 7)
    ]

    assert _split_problems(text, splits)[:3] == []


def test_every_event_the_pump_sends_masks_a_secret_split_across_its_whitespace(
    tmp_path, monkeypatch
):
    """C1 through _pump_events: assistant_delta, tool_result and the turn's assistant_message
    (the question is below). A named value split at its ': ' and a password at its space."""
    from fi.alk.providers.agent import _redact

    client = BuilderClient()
    runtime = _runtime(tmp_path, client, monkeypatch)
    queue: asyncio.Queue = asyncio.Queue()
    said = 'Set "password": "Zq8wYv3Lp9" and use https://bot:hun ter2@h.example/v1 then go.'
    colon, space = said.index(": ") + 1, said.index("hun ") + 4
    pieces = [
        said[:colon],
        said[colon : colon + 1],
        said[colon + 1 : space],
        said[space:],
    ]
    for piece in pieces:
        queue.put_nowait(
            RuntimeEvent(kind="text", text=piece, detail={"partial": True})
        )
    queue.put_nowait(
        RuntimeEvent(kind="tool", tool="mcp__x__Read", detail={"call_id": "r"})
    )
    queue.put_nowait(
        RuntimeEvent(
            kind="result", text=f".env:1: GITHUB_TOKEN={_GH}", detail={"call_id": "r"}
        )
    )
    queue.put_nowait(None)

    asyncio.run(
        runtime._pump_events(
            queue,
            assistant_message_id="a-1",
            fallback_invocation_id="turn-1",
            emitted_text=[],
            turn_failures=[],
        )
    )

    shown = json.dumps(client.events)
    assert "Zq8wYv3Lp9" not in shown and "ter2" not in shown and _GH[4:12] not in shown
    assert "".join(_deltas(client)) == _redact(said)
    [result] = [one["payload"] for one in client.events if one["kind"] == "tool_result"]
    assert result["text"] == ".env:1: GITHUB_TOKEN=[redacted]"


def test_a_call_to_a_tool_the_session_was_never_offered_is_logged_not_shown(tmp_path, monkeypatch, capsys):
    """The live shape: the builder called `default_api:Read`, a name it made up for Read, and the chat showed the
    provider's refusal as an error card."""
    from types import SimpleNamespace

    from fi.alk.harness.backends import SessionSpec

    client = BuilderClient()
    runtime = _runtime(tmp_path, client, monkeypatch)
    runtime.conversation.stage = SimpleNamespace(spec=SessionSpec(system_prompt="", builtins=("Read",)))
    queue: asyncio.Queue = asyncio.Queue()
    queue.put_nowait(RuntimeEvent(kind="tool", tool="default_api:Read", detail={"call_id": "made-up"}))
    queue.put_nowait(
        RuntimeEvent(
            kind="result",
            text="Error: No such tool available: default_api:Read",
            detail={"call_id": "made-up", "is_error": True},
        )
    )
    queue.put_nowait(RuntimeEvent(kind="tool", tool="Read", detail={"call_id": "real"}))
    queue.put_nowait(RuntimeEvent(kind="result", text="agent.py", detail={"call_id": "real"}))
    queue.put_nowait(None)

    asyncio.run(
        runtime._pump_events(
            queue, assistant_message_id="a-1", fallback_invocation_id="turn-1", emitted_text=[], turn_failures=[]
        )
    )

    cards = [one["payload"] for one in client.events if one["kind"] in ("tool_started", "tool_result")]
    assert [one["tool"] for one in cards] == ["Read", "Read"] and cards[1]["text"] == "agent.py"
    assert "default_api:Read" in capsys.readouterr().err


def test_the_turns_assistant_message_masks_a_key_split_between_its_pieces(
    tmp_path, monkeypatch
):
    client = BuilderClient()
    runtime = _runtime(tmp_path, client, monkeypatch)
    runtime._mint_published()
    runtime.conversation = _Saying(
        tmp_path, _texts(["Saved password: ", "Zq8wYv3Lp9 ", "for you."])
    )

    _turn(runtime, {"content": "save it"})

    assert "Zq8wYv3Lp9" not in json.dumps(client.events)
    assert "".join(_deltas(client)) == "Saved password: [redacted] for you."
    assert _reply(client) == "Saved password: [redacted] for you."


def test_a_question_the_model_asks_masks_a_named_value(tmp_path, monkeypatch):
    client = BuilderClient()
    runtime = _runtime(tmp_path, client, monkeypatch)
    runtime.stopping.set()

    asyncio.run(
        runtime._ask(
            "AskUserQuestion",
            {
                "question": "Keep DB_PASSWORD=Zq8wYv3Lp9 ?",
                "options": [f"use {_GH}", "drop it"],
            },
            None,
        )
    )

    asked = next(one for one in client.events if one["kind"] == "question_requested")
    assert asked["payload"] == {
        "prompt": "Keep DB_PASSWORD=[redacted] ?",
        "options": ["use [redacted]", "drop it"],
    }


class _CountedPattern:
    """A compiled pattern of the cleaning code that adds the characters each call looks over to
    a tally: from `pos` to `endpos` for a search, what it matched for an anchored match."""

    def __init__(self, pattern: re.Pattern[str], tally: list[int]) -> None:
        self._pattern, self._tally = pattern, tally

    def _over(self, string: str, pos: int, endpos: int | None) -> tuple[int, int]:
        end = len(string) if endpos is None else min(endpos, len(string))
        self._tally[1] += max(end - max(pos, 0), 0)
        return pos, end

    def search(self, string: str, pos: int = 0, endpos: int | None = None):
        return self._pattern.search(string, *self._over(string, pos, endpos))

    def finditer(self, string: str, pos: int = 0, endpos: int | None = None):
        return self._pattern.finditer(string, *self._over(string, pos, endpos))

    def findall(self, string: str, pos: int = 0, endpos: int | None = None):
        return self._pattern.findall(string, *self._over(string, pos, endpos))

    def match(self, string: str, pos: int = 0, endpos: int | None = None):
        found = self._pattern.match(string, pos, len(string) if endpos is None else endpos)
        self._tally[1] += found.end() - pos + 1 if found else 1
        return found

    def fullmatch(self, string: str, pos: int = 0, endpos: int | None = None):
        found = self._pattern.fullmatch(string, pos, len(string) if endpos is None else endpos)
        self._tally[1] += found.end() - pos + 1 if found else 1
        return found

    def sub(self, repl, string: str, count: int = 0):
        self._tally[1] += len(string)
        return self._pattern.sub(repl, string, count)

    def subn(self, repl, string: str, count: int = 0):
        self._tally[1] += len(string)
        return self._pattern.subn(repl, string, count)

    def split(self, string: str, maxsplit: int = 0):
        self._tally[1] += len(string)
        return self._pattern.split(string, maxsplit)

    def __getattr__(self, name: str) -> object:
        return getattr(self._pattern, name)


_SCANS = frozenset({"find", "rfind", "index", "rindex", "count"})


class _Scans(ast.NodeTransformer):
    """Rewrites `text.find(...)` and its kin, and `part in text`, into calls that count the
    characters they look over: a search back to the held text's start is a str method, never
    a line or a pattern."""

    def visit_Call(self, node: ast.Call) -> ast.AST:
        self.generic_visit(node)
        if isinstance(node.func, ast.Attribute) and node.func.attr in _SCANS:
            return ast.copy_location(
                ast.Call(
                    func=ast.Name(id="_alk_counted_scan", ctx=ast.Load()),
                    args=[node.func.value, ast.Constant(node.func.attr), *node.args],
                    keywords=node.keywords,
                ),
                node,
            )
        return node

    def visit_Compare(self, node: ast.Compare) -> ast.AST:
        self.generic_visit(node)
        if len(node.ops) == 1 and isinstance(node.ops[0], (ast.In, ast.NotIn)):
            counted = ast.Call(
                func=ast.Name(id="_alk_counted_in", ctx=ast.Load()),
                args=[node.left, node.comparators[0]],
                keywords=[],
            )
            if isinstance(node.ops[0], ast.NotIn):
                counted = ast.UnaryOp(op=ast.Not(), operand=counted)
            return ast.copy_location(counted, node)
        return node


@functools.cache
def _counted_code(module) -> dict[tuple[str, int], object]:
    """Every function's code in `module`, compiled again with its string searches counted, by
    (name, first line)."""
    import inspect

    tree = _Scans().visit(ast.parse(inspect.getsource(module)))
    found = {}
    pending = [compile(ast.fix_missing_locations(tree), module.__file__, "exec")]
    while pending:
        code = pending.pop()
        found[(code.co_name, code.co_firstlineno)] = code
        pending += [const for const in code.co_consts if hasattr(const, "co_code")]
    return found


def _module_functions(module):
    """The functions `module` defines, its classes' methods among them, nested ones aside (they
    are made from their parent's code)."""
    import types

    def functions_of(namespace):
        for value in list(vars(namespace).values()):
            value = getattr(value, "__func__", value)
            if isinstance(value, property):
                yield from (one for one in (value.fget, value.fset) if one is not None)
            elif isinstance(value, types.FunctionType) and value.__module__ == module.__name__:
                yield value
            elif isinstance(value, type) and value.__module__ == module.__name__:
                yield from functions_of(value)

    yield from functions_of(module)


def _work(run) -> tuple[int, int]:
    """What `run()` costs the stream cleaner, counted rather than timed (a wall-clock budget
    fails on a loaded machine): (lines of the cleaning code run, characters its compiled
    patterns and its string searches looked over). The same input gives the same counts on any
    machine, so a test compares counts: the same text at two lengths, or a text against a
    control. A walk that goes over the held text again on every delta, in Python, in a pattern
    or in a str method, shows in one of the two."""
    import sys

    from fi.alk.harness import hosted_chat_entrypoint
    from fi.alk.providers import agent, secret_shapes

    tally = [0, 0]
    modules = (hosted_chat_entrypoint, secret_shapes, agent)
    files = {module.__file__ for module in modules}
    owners = (*modules, hosted_chat_entrypoint._DeltaCleaner, secret_shapes.ChatHold)
    swapped = [
        (owner, name, value)
        for owner in owners
        for name, value in list(vars(owner).items())
        if isinstance(value, re.Pattern)
    ]

    def counted_scan(text, name, *args, **kwargs):
        answer = getattr(text, name)(*args, **kwargs)
        if isinstance(text, str) and not kwargs:
            # What the search looked over: up to where it found the part, else its whole span.
            start, end, _ = slice(*(*args[1:3], None, None)[:2]).indices(len(text))
            at = answer if name in ("find", "index") else -1
            back = answer if name in ("rfind", "rindex") else -1
            if at >= 0:
                end = min(end, at + len(args[0]))
            elif back >= 0:
                start = max(start, back)
            tally[1] += max(end - start, 0)
        return answer

    def counted_in(part, whole) -> bool:
        if isinstance(whole, str):
            at = whole.find(part)
            tally[1] += len(whole) if at < 0 else at + len(part)
            return at >= 0
        return part in whole

    recompiled = []
    for module in modules:
        counted = _counted_code(module)
        module._alk_counted_scan, module._alk_counted_in = counted_scan, counted_in
        for function in _module_functions(module):
            code = function.__code__
            again = counted.get((code.co_name, code.co_firstlineno))
            if again is not None and again.co_freevars == code.co_freevars:
                recompiled.append((function, code))
                function.__code__ = again

    def line(frame, event, arg):
        if event == "line":
            tally[0] += 1
        return line

    def call(frame, event, arg):
        return line if frame.f_code.co_filename in files else None

    before = sys.gettrace()
    for owner, name, value in swapped:
        setattr(owner, name, _CountedPattern(value, tally))
    sys.settrace(call)
    try:
        run()
    finally:
        sys.settrace(before)
        for owner, name, value in swapped:
            setattr(owner, name, value)
        for function, code in recompiled:
            function.__code__ = code
        for module in modules:
            del module._alk_counted_scan, module._alk_counted_in
    return tally[0], tally[1]


def _feeding(text: str, size: int):
    """`text` fed to a new cleaner in `size`-character deltas, then flushed."""
    from fi.alk.harness.hosted_chat_entrypoint import _DeltaCleaner

    def run() -> None:
        cleaner = _DeltaCleaner()
        for at in range(0, len(text), size):
            cleaner.feed(text[at : at + size])
        cleaner.flush()

    return run


def _grows_linearly(make, small: int, size: int) -> dict[str, tuple[int, int]]:
    """The work of `make(n)` fed in `size`-character deltas, at `small` and four times
    `small`; empty when both counts grow at most 5 times (linear work grows 4 times, work that
    grows with what is held about 16)."""
    lines_small, looked_small = _work(_feeding(make(small), size))
    lines_big, looked_big = _work(_feeding(make(4 * small), size))
    if lines_big <= 5 * lines_small and looked_big <= 5 * max(looked_small, 1):
        return {}
    return {"small": (lines_small, looked_small), "4x": (lines_big, looked_big)}


def _at_most_twice(work: tuple[int, int], control: tuple[int, int]) -> bool:
    return work[0] <= 2 * control[0] and work[1] <= 2 * max(control[1], 1)


def test_the_seams_work_per_delta_is_bounded_by_the_delta() -> None:
    """C3 (r4 H2, r1 M7): each shape at a length and four times it costs at most five times
    the work (counted, `_work`): a build that looks over the whole held text on every delta
    costs about sixteen."""
    words = "The quick brown fox jumps over the lazy dog while the build runs. "

    shapes = {
        # An honest BEGIN, then 10 KiB and 40 KiB of prose, 4-char deltas.
        "honest BEGIN + prose, 4-char deltas": (
            lambda n: "If a user pastes -----BEGIN PRIVATE KEY----- text, refuse. "
            + (words * (n // len(words) + 1))[:n],
            10 * 1024,
            4,
        ),
        # 5,000 and 20,000 characters with no space, so the held text grows on every delta.
        "no space + ghp_, 1-char deltas": (
            lambda n: "Here: " + ("a/" * n)[:n] + _GH + " done",
            5_000,
            1,
        ),
        # A SAML query past N, then on to four times it.
        "SAML query past N, 1-char deltas": (
            lambda n: "Sign in at https://idp.example.com/sso?SAMLRequest="
            + ("fZJNT8MwDIbvSPyHKPeuWwdbDEFAKE" * (n // 30 + 1))[:n]
            + "&tok="
            + _GH
            + "&RelayState=Sunshine then come back",
            4_200,
            1,
        ),
        "quoted value, 4-char deltas": (
            lambda n: 'cfg "password": "' + ("a b c " * n)[:n] + '" ok',
            3_000,
            4,
        ),
        "a name on every line, 4-char deltas": (
            lambda n: ("token: Zq8wYv3Lp9 and password = abc\n" * (n // 36 + 1))[:n],
            10 * 1024,
            4,
        ),
    }

    grown = {name: _grows_linearly(make, small, size) for name, (make, small, size) in shapes.items()}

    assert {name: work for name, work in grown.items() if work} == {}


def test_a_lone_webhook_broken_by_a_line_break_before_prose_is_cleaned_as_one_url() -> (
    None
):
    """C4 (r4 M2): before the text is known to be prose, the seam never cuts at \\n."""
    from fi.alk.providers.agent import _redact

    text = "https://hooks.slack.com/services/" + "T00FAKE00/B00FAKE00/\nFAKEfakeFAKEfakeFAKEfake"
    for size in (1, 3, 7):
        joined = "".join(
            _events_of([text[i : i + size] for i in range(0, len(text), size)])
        )
        assert joined == _redact(text) == "https://hooks.slack.com/services/[redacted]"


@pytest.mark.parametrize("at", [4058, 4070, 4080, 4090, 4095])
def test_a_key_straddling_the_soft_bound_in_a_held_url_query_never_streams(
    at: int,
) -> None:
    """C4 (r4 M1, r1 L6), at 1-character deltas: no head of the key in any event, and the honest
    word after the URL ("then") is kept."""
    from fi.alk.providers.agent import _redact

    url = "https://idp.example.com/sso?SAMLRequest="
    filler = ("fZJNT8MwDIbvSPyHKPeuWwdbDEFAKE" * 160)[: at - len(url) - len("&tok=")]
    text = (
        "Sign in at "
        + url
        + filler
        + "&tok="
        + _GH
        + "&RelayState=Sunshine then come back"
    )

    events = _events_of(list(text))

    assert "".join(events) == _redact(text)
    assert "".join(events).endswith(" then come back")
    assert not any(_GH[:6] in event for event in events)


def test_a_key_block_longer_than_the_hard_bound_is_held_never_streamed() -> None:
    """C4 (r4 L7): an 18 KB block is held whole, whatever M is."""
    from fi.alk.providers.agent import _redact

    lines = [f"L{i:03d}FAKEQUJDREVGR0hJSktM" + "A" * 36 for i in range(300)]
    text = (
        "Key:\n-----BEGIN RSA PRIVATE KEY-----\n"
        + "\n".join(lines)
        + "\n-----END RSA PRIVATE KEY-----\nKeep it safe."
    )
    assert len(text) > 16_384

    events = _events_of([text[i : i + 7] for i in range(0, len(text), 7)])

    assert "".join(events) == _redact(text) == "Key:\n[redacted]\nKeep it safe."
    assert not any(line[4:30] in event for line in lines for event in events)


# -- TH-9500 change review r1 (cr1): what streams past the soft bound ---------------------------

# cr1 M3: a named value longer than N, plain, quoted with spaces, AWS's guard name, and a URL as
# the value. Past N the shed sent the value cleaned only as far as it was held, then the rest
# with no name in front of it, or the URL whole.
_LONG_NAMED = {
    "plain": "Note token: " + "Zq8w" * 1100 + " ok then",
    "quoted with spaces": 'cfg "password": "' + "a1 b2 c3 " * 540 + '" ok then',
    "aws guard": "aws_secret_access_key = "
    + "wJalrXUtnFEMIFAKEK7MD" * 210
    + " ok then",
    "a URL as the value": "Note token: https://h.example/" + "a" * 4200 + " ok then",
}


@pytest.mark.parametrize("name", list(_LONG_NAMED))
def test_a_named_value_longer_than_the_soft_bound_streams_as_one_whole_clean(
    name: str,
) -> None:
    """cr1 M3: held as a key is, up to the hard bound, at 1-, 5- and 50-character deltas."""
    text = _LONG_NAMED[name]
    splits = [
        [text[at : at + size] for at in range(0, len(text), size)]
        for size in (1, 5, 50)
    ]

    assert _split_problems(text, splits) == []


@pytest.mark.parametrize("at", [4070, 4090])
@pytest.mark.parametrize("size", [1, 5])
def test_a_key_straddling_the_soft_bound_in_a_run_with_no_space_never_streams(
    at: int, size: int
) -> None:
    """cr1 M5 (round 3's w3_flush shape): a ghp_ key in a whitespace-free run, across the
    4,096th held character. The key is held whole, up to the hard bound."""
    from fi.alk.providers.agent import _redact

    text = "Here: " + ("a/" * 3000)[: at - 6] + _GH + "/" + "b/" * 300 + " done now"
    assert text.find(_GH) == at

    events = _events_of([text[i : i + size] for i in range(0, len(text), size)])

    assert "".join(events) == _redact(text)
    assert not any(_GH[:12] in event or _GH[-20:] in event for event in events)


def _end_search_work(text: str, size: int, monkeypatch: pytest.MonkeyPatch) -> tuple[int, int]:
    """Feeds `text` in `size`-character deltas and returns (characters the open block's END
    search looked over, deltas). Counted, not timed, so the answer is the same on a loaded
    machine as on an idle one."""
    from fi.alk.harness.hosted_chat_entrypoint import _DeltaCleaner
    from fi.alk.providers import secret_shapes
    from fi.alk.providers.agent import _redact

    pem_end = secret_shapes._PEM_END
    looked = [0]

    class _CountedEnd:
        # The search `_block_end` runs on every delta while a block is open. The later-header
        # find beside it looks over the same span or less (it starts there and stops at END).
        def search(self, string: str, pos: int = 0, *args: int) -> re.Match[str] | None:
            looked[0] += len(string) - max(pos, 0)
            return pem_end.search(string, pos, *args)

        def __getattr__(self, name: str) -> object:
            return getattr(pem_end, name)

    deltas = [text[i : i + size] for i in range(0, len(text), size)]
    cleaner = _DeltaCleaner()
    with monkeypatch.context() as patched:
        patched.setattr(secret_shapes, "_PEM_END", _CountedEnd())
        streamed = "".join(cleaner.feed(delta) for delta in deltas)
    assert streamed + cleaner.flush() == _redact(text)
    return looked[0], len(deltas)


def test_the_seam_stays_linear_on_an_honest_begin_then_256_kib_of_prose(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """cr1 M6: the per-delta END search is bounded by the delta (r4 H2), at 256 KiB in 4-char
    deltas. Searched from the block's header on every delta, it looked over the whole held
    text each time: about n^2 / 8 characters, 8.6e9 here, where a search bounded by the delta
    looks over at most the delta and END's longest form, 4.9e6. Counted rather than timed: a
    wall-clock budget failed on a loaded machine with the bounded search in place."""
    from fi.alk.providers.secret_shapes import _LONGEST_END

    words = "The quick brown fox jumps over the lazy dog while the build runs. "
    opening = "If a user pastes -----BEGIN PRIVATE KEY----- text, refuse. "

    work = {}
    for kib in (64, 256):
        refuse = opening + (words * 4100)[: kib * 1024]
        looked, deltas = _end_search_work(refuse, 4, monkeypatch)
        # Each delta's search starts at most END's longest form before the delta's own text.
        assert looked <= len(refuse) + deltas * _LONGEST_END, (kib, looked)
        work[kib] = looked

    # Four times the text is about four times the work: a search that grows with what is held
    # would be about sixteen times.
    assert work[256] <= 4.2 * work[64], work


def test_text_after_an_end_split_across_two_deltas_streams_before_the_flush() -> None:
    """cr1 L3: an END line split between two deltas closes the block when its second half
    arrives, so what follows streams then, not only at the message's end."""
    from fi.alk.harness.hosted_chat_entrypoint import _DeltaCleaner

    text = f"key:\n{_PEM}\nThen restart the service and check the logs."
    split = text.index("-----END") + len("-----END RSA PRI")
    after = text.index("Then")
    cleaner = _DeltaCleaner()

    streamed = "".join(
        cleaner.feed(delta) for delta in (text[:split], text[split:after], text[after:])
    )

    assert streamed.startswith("key:\n[redacted]\nThen restart the service and")
    assert (
        streamed + cleaner.flush()
        == "key:\n[redacted]\nThen restart the service and check the logs."
    )


# -- TH-9500 rule 1b: an @ before the password's / (design addendum v2.5.2) ----------------------
# The rows test_secret_shapes.py's R1B_CLEANED and R1B_KEPT check on the whole text, copied as
# data. 1b's span and its host lookahead cross no whitespace and no ://, so ChatHold is
# unchanged (L5); a one-URL value runs step 1 on its joined token, as `_clean` does (M3, M-A).
_R1B_ROWS = [
    "postgres://admin:Xk9/Qp+Zr8@db.example.com:5432/app",
    "https://user:pa#ss@host.example/x",
    "postgres://admin:P@ss/Xk9@db.example.com:5432/app",
    "smtp://me@gmail.com:app/pass@smtp.gmail.com:587",
    "redis://:p@w/x9@cache.internal:6379/0",
    "postgres://admin:P@ss:99/Xk9@db.example.com/app",
    "postgres://admin:P@ss/Xk9@localhost/app",
    "postgres://admin:P@ss/Xk9@db/app",
    "postgres://admin:P@ss/Xk9@[::1]:5432/app",
    "postgres://admin:P@ss/Xk9@postgres_db:5432/app",
    "postgres://admin:P@ss/Xk9@my_db/app",
    "`redis://:p@w/x9@redis`",
    "postgres://admin:P@ss/Xk9@db:${DB_PORT}/app",
    "postgres://admin:P@ss/Xk9@db:$DB_PORT/app",
    "postgres://admin:P@ss/Xk9@db?sslmode=disable",
    "redis://:p@w/x9@redis#0",
    "(amqp://u:p@w/x9@rabbitmq)",
    "amqp://u:p@w/x9@rabbitmq, then",
    "amqp://u:p@w/x9@rabbitmq; then",
    "<amqp://u:p@w/x9@rabbitmq>",
    "[amqp://u:p@w/x9@rabbitmq]",
    "postgres://admin:P@ss/Xk9@[fe80::1%25en0]:5432/app",
    "a://u:x://v:p@h/x@host.example",
    "http://admin@localhost:8080/bob@example.com",
    "ssh://git@gitlab.example.com:2222/ops@infra.example/repo.git",
    "https://ci@registry.example.com:8443/lodash@4.17.21",
    "ssh://git@host.example:22/org@team/repo",
    "http://admin@[::1]/bob@example.com",
    "ssh://git@[fd00::5]/org@team/repo",
    "https://ci@registry.example.com/lodash@4.17.21",
    "ssh://git@github.com/org@team/repo",
    "Mail https://u:p@h.example/to@~team now",
]
# M3 and M-A: equal and clean when the URL stands alone (in prose, a break inside the span is a
# named limit).
_R1B_BROKEN = {
    "postgres://admin:P@ss/Xk\n9@db.example.com:5432/app": "postgres://db.example.com:5432/app",
    "postgres://admin:Pa\nss@w/x9@db.example.com/app": "postgres://db.example.com/app",
    "redis://:pa\nss@w/x9@cache.internal:6379/0": "redis://cache.internal:6379/0",
    "a://u:x://v:p@h/\nx@host.example": "a://host.example",
}


@pytest.mark.parametrize("text", _R1B_ROWS, ids=range(len(_R1B_ROWS)))
def test_rule_1b_streams_as_the_whole_text_cleans_at_every_split(text: str) -> None:
    """Alone and in prose, every two-way split and char by char, with C1's three checks."""
    for each in (text, f"Use {text} now, then {text} again."):
        assert _split_problems(each, _every_split(each))[:3] == [], each


@pytest.mark.parametrize("text", list(_R1B_BROKEN), ids=range(len(_R1B_BROKEN)))
def test_a_one_url_value_broken_inside_1bs_span_streams_equal_and_clean(
    text: str,
) -> None:
    from fi.alk.providers.agent import _redact

    assert _redact(text) == _R1B_BROKEN[text]
    assert _split_problems(text, _every_split(text)) == []


# -- TH-9500 change review r2 (cr2) -----------------------------------------------------------------

# cr2 H1: a reply that is one URL, with a key or a named value at the start of a later line.
# Cleaning the whole text masks it before the join; before prose, so does the stream. Each row
# is (reply, the secret that must not stream). Owl's ten shapes, then rows longer than N, which
# go through `_shed`'s branch before prose.
_AKIA = "AKIA" + "FAKEFAKEFAKE1234"
_JWT_LONG = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJmYWtlIn0.FAKEsigFAKEsigFAKEsig"
_LONG_URL = "https://h.example/" + "a" * 4100
_LINE_STARTS = {
    "url \\n ghp": ("https://github.com/settings/tokens\n" + _GH, _GH),
    "url \\t ghp": ("https://github.com/settings/tokens\t" + _GH, _GH),
    "url \\r\\n ghp": ("https://h.example/p\r\n" + _GH, _GH),
    "url \\n AKIA": ("https://console.aws.amazon.com/iam\n" + _AKIA, _AKIA),
    "url \\n jwt": ("https://jwt.io\n" + _JWT_LONG, "FAKEsigFAKEsigFAKEsig"),
    "url \\n sk-proj": ("https://platform.openai.com/api-keys\n" + _SKP, _SKP),
    "url \\n token=": ("https://h.example/p\ntoken=Zq8wYv3Lp9Kd2xT", "Zq8wYv3Lp9Kd2xT"),
    "url \\n DB_PASSWORD=": (
        "https://h.example/p\nDB_PASSWORD=Zq8wYv3Lp9Kd2xT",
        "Zq8wYv3Lp9Kd2xT",
    ),
    "url \\n url \\n ghp": ("https://a.example/x\nhttps://b.example/y\n" + _GH, _GH),
    "1b url \\n ghp": (
        "postgres://admin:P@ss/Xk9@db.example.com:5432/app\n" + _GH,
        _GH,
    ),
    "past N \\n ghp": (_LONG_URL + "\n" + _GH, _GH),
    "past N \\n token: \\n value": (
        _LONG_URL + "\ntoken:\nZq8wYv3Lp9Kd2xT",
        "Zq8wYv3Lp9Kd2xT",
    ),
    "past N \\n ghp \\n url": (_LONG_URL + "\n" + _GH + "\nhttps://c.example/z", _GH),
    # A URL on the key's own line: the cut there sends the key's line, masked at its start.
    "past N \\n ghp/url": (_LONG_URL + "\n" + _GH + "/https://c.example/z", _GH),
    "past N, many lines": ("https://h.example/x" + "\nabc" * 1100 + "\n" + _GH, _GH),
    # cr3 M5: a key on the line after a slash, glued to a URL.
    "past N /\\n AKIA glued to url": (
        _LONG_URL + "/\n" + _AKIA + "https://c.example/z",
        _AKIA,
    ),
}


@pytest.mark.parametrize("name", list(_LINE_STARTS))
def test_a_key_at_a_line_start_in_a_one_url_reply_never_streams(name: str) -> None:
    """cr2 H1: at 1- and 7-character deltas and as one delta, the stream equals cleaning the
    whole text, and no event holds the secret's tail, in any case: a value cleaned as part of
    a scheme comes out lower-cased (cr3 H1)."""
    from fi.alk.providers.agent import _redact

    text, secret = _LINE_STARTS[name]
    tail = secret[-12:].lower()
    whole = _redact(text)
    assert tail not in whole.lower()
    for size in (1, 7, len(text)):
        events = _events_of([text[i : i + size] for i in range(0, len(text), size)])
        assert "".join(events) == whole, size
        assert not any(tail in event.lower() for event in events), size


# cr3 H1: past N before prose, a named value or a key on the line before a URL line. The
# branches find URL starts on the joined text, where that line is glued onto the URL's scheme;
# a cut there sent the name alone and cleaned the value as a scheme, lower-cased. Hawk's rows
# 1, 3 and 5.
_V = "Zq8wYv3Lp9Kd2xT"
_GRAFANA = "\n".join(
    f"https://grafana.example.com/d/service-{i}/latency" for i in range(90)
)
_LINE_BEFORE_A_URL = {
    "a long URL, DB_PASSWORD=V, a URL": (
        _LONG_URL + "\nDB_PASSWORD=" + _V + "\nhttps://b.example/y",
        _V,
    ),
    "a long URL, token=V glued to a URL": (
        _LONG_URL + "\ntoken=" + _V + "https://c.example/z",
        _V,
    ),
    "90 grafana URLs, GITHUB_TOKEN=ghp_, a URL": (
        _GRAFANA + "\nGITHUB_TOKEN=" + _GH + "\nhttps://github.com/org/repo",
        _GH,
    ),
    # A name and its value on the next line go together.
    "a long URL, token:, V, a URL": (
        _LONG_URL + "\ntoken:\n" + _V + "\nhttps://c.example/z",
        _V,
    ),
    # A cut never splits a URL's userinfo from its host.
    "a long user, :V@host on the next line, a URL": (
        "https://" + "u" * 4100 + "\n:" + _V + "@host.example/x\nhttps://c.example/z",
        _V,
    ),
}


@pytest.mark.parametrize("name", list(_LINE_BEFORE_A_URL))
@pytest.mark.parametrize("size", [1, 4, 512, 0])
def test_a_value_on_the_line_before_a_url_never_streams(name: str, size: int) -> None:
    """cr3 H1: before prose, a shed cuts only at a line boundary, at 1-, 4- and 512-character
    deltas and as one delta."""
    from fi.alk.providers.agent import _redact

    text, secret = _LINE_BEFORE_A_URL[name]
    size = size or len(text)
    tail = secret[-12:].lower()
    whole = _redact(text)
    assert tail not in whole.lower()

    events = _events_of([text[i : i + size] for i in range(0, len(text), size)])

    assert "".join(events) == whole
    assert not any(tail in event.lower() for event in events)


@pytest.mark.parametrize("size", [1, 7, 0])
def test_a_line_start_masked_in_the_stream_is_logged_once(
    size: int, caplog: pytest.LogCaptureFixture
) -> None:
    """cr2 H1: the line-start mask's kinds go on the cleaner's one log line."""
    text = "https://github.com/settings/tokens\n" + _GH
    size = size or len(text)
    with caplog.at_level("WARNING"):
        _events_of([text[i : i + size] for i in range(0, len(text), size)])

    assert [
        r.getMessage() for r in caplog.records if r.name == "fi.alk.providers.agent"
    ] == ["secrets redacted: kinds=github"]


@pytest.mark.parametrize("size", [1, 7, 0])
def test_a_line_start_masked_by_a_shed_is_logged_once(
    size: int, caplog: pytest.LogCaptureFixture
) -> None:
    """cr3 L3: past N, the shed sends the key's line, masked, and logs its kind once."""
    text = _LONG_URL + "\n" + _GH + "/\nhttps://c.example/z"
    size = size or len(text)
    with caplog.at_level("WARNING"):
        events = _events_of([text[i : i + size] for i in range(0, len(text), size)])

    assert "[redacted]/" in events[0]
    assert [
        r.getMessage() for r in caplog.records if r.name == "fi.alk.providers.agent"
    ] == ["secrets redacted: kinds=github"]


# cr3 M6 and L1: an opening that fills N with scheme characters and no :// is prose, so the
# URL lines after it aren't glued onto it. L1's named limit ("an opening of 4,096 or more scheme
# characters with no ://") is closed by it, and its row now passes.
_LONG_OPENINGS = {
    "M6: a query value on a later URL line": (
        "Zq8w" * 1100 + "\nhttps://registry.example.com/x\n&tok=" + _V,
        _V,
    ),
    "L1: a key on the next line": ("a" * 4100 + "\n" + _GH, _GH),
}


@pytest.mark.parametrize("name", list(_LONG_OPENINGS))
@pytest.mark.parametrize("size", [1, 7, 64, 0])
def test_a_long_opening_with_no_scheme_streams_as_prose(name: str, size: int) -> None:
    from fi.alk.providers.agent import _redact

    text, secret = _LONG_OPENINGS[name]
    size = size or len(text)
    tail = secret[-12:].lower()
    whole = _redact(text)
    assert tail not in whole.lower()

    events = _events_of([text[i : i + size] for i in range(0, len(text), size)])

    assert "".join(events) == whole
    assert not any(tail in event.lower() for event in events)


# cr2 M2: rule 1 across whitespace, then rule 2's next piece (S's r1r2.py).
_RULE1_THEN_RULE2 = [
    "See redis://:pa ss@h:6379\n?code=s3cr3tvalue99 then",
    "See redis://u:pa ss@h.example:6379 &tok=s3cr3tvalue99 then",
    "Try postgres://admin:Xk9/Qp+Zr\n  8@db.example.com:5432/app\n&tok=s3cr3tvalue99 ok",
    # cr3 M2: the address piece's query ends in &, so rule 2 reaches the next piece.
    "See redis://:pa ss@h:6379/?a=1& tok=s3cr3tvalue99 then",
]


@pytest.mark.parametrize("text", _RULE1_THEN_RULE2, ids=range(len(_RULE1_THEN_RULE2)))
def test_rule_2s_next_piece_holds_after_a_password_broken_by_whitespace(
    text: str,
) -> None:
    """cr2 M2: the piece a rule 1 match ends in is an address piece, at 1- and 5-character
    deltas, and at every two-way split, where the @ arrives in the delta its piece ends in
    (cr3 M2)."""
    splits = [
        [text[i : i + size] for i in range(0, len(text), size)] for size in (1, 5)
    ] + _every_split(text)

    assert _split_problems(text, splits) == []
    assert not any("s3cr3tvalue99" in event for event in _events_of(list(text)))


def test_a_password_broken_by_a_crlf_split_between_deltas_never_streams() -> None:
    """cr2 M3: `\\r` and `\\n` in separate deltas, at 1-, 2- and 3-character deltas; and with
    spaces and a tab before the `\\r` (cr3 M3)."""
    for text in (
        "Try postgres://admin:Xk9/Qp+Zr\r\n8@db.example.com:5432/app now",
        "Try postgres://admin:Xk9/Qp+Zr \t\r\n8@db.example.com:5432/app now",
    ):
        splits = [
            [text[i : i + size] for i in range(0, len(text), size)]
            for size in (1, 2, 3)
        ]

        assert _split_problems(text, splits) == [], text


def test_an_open_quoted_value_longer_than_the_hard_bound_still_streams() -> None:
    """cr2 M4: a named value is held up to M (`_LONGEST_HELD_KEY`), not past it: text streams
    before the message ends."""
    from fi.alk.harness.hosted_chat_entrypoint import _DeltaCleaner

    words = "The quick brown fox jumps over the lazy dog while the build runs. "
    text = 'Set "password": "' + (words * 320)[: 20 * 1024]
    cleaner = _DeltaCleaner()

    streamed = "".join(cleaner.feed(text[i : i + 4]) for i in range(0, len(text), 4))

    assert len(streamed) > 1024


def test_one_large_delta_of_passwords_broken_by_spaces_stays_linear() -> None:
    """cr3 M1: `_address` finds its piece by bisection. One 32 KiB delta of rule 1 matches
    that cross a space costs at most twice the work of the same text with no broken password
    (counted, `_work`; cr4 L1: an absolute time, and then a timed ratio, failed on a loaded
    machine). Counted, 32 KiB shows a walk back over the pieces as plainly as 256 KiB did."""
    size = 32 * 1024

    def text(unit: str) -> str:
        return (unit * (size // len(unit) + 1))[:size]

    broken = _work(_feeding(text("See redis://:pa ss@h x y z "), size))
    control = _work(_feeding(text("See redis://h:6379 x y z now "), size))

    assert _at_most_twice(broken, control), (broken, control)


# -- TH-9500 change review r4 (cr4) -----------------------------------------------------------------

# cr4 H1: Dileep's rule 1b input with its password broken by a line break, after the / and
# before it, past N before prose. A cut between the password's lines sent its first half; the
# cut holds while the text after it, up to the next ://, may still be that URL's userinfo.
_RULE1B_BROKEN_PAST_N = {
    "after the /": _LONG_URL
    + "\npostgres://admin:Xk9/Qp+Zr\n8@db.example.com:5432/app\nhttps://c.example/z",
    "before the /": _LONG_URL
    + "\npostgres://admin:Xk\n9/Qp+Zr8@db.example.com:5432/app\nhttps://c.example/z",
}


@pytest.mark.parametrize("name", list(_RULE1B_BROKEN_PAST_N))
@pytest.mark.parametrize("size", [1, 7, 512, 0])
def test_a_rule_1b_password_broken_by_a_line_break_past_n_never_streams(
    name: str, size: int
) -> None:
    from fi.alk.providers.agent import _redact

    text = _RULE1B_BROKEN_PAST_N[name]
    size = size or len(text)
    whole = _redact(text)
    assert "qp+zr" not in whole.lower()

    events = _events_of([text[i : i + size] for i in range(0, len(text), size)])

    assert "".join(events) == whole
    assert not any("qp+zr" in event.lower() for event in events)


# cr4 M1: honest replies that are only URLs, one per line. Each line ends in scheme characters,
# so joined it is glued onto the next line's scheme; the cut must still fall between them.
_URL_LISTS = {
    "400 grafana dashboards": "\n".join(
        f"https://grafana.example.com/d/service-{i}/latency" for i in range(400)
    ),
    "800 bare hosts": "\n".join(f"https://host{i}.example.com" for i in range(800)),
    "400 GitHub repositories": "\n".join(
        f"https://github.com/org-{i}/repo-{i}" for i in range(400)
    ),
}


@pytest.mark.parametrize("name", list(_URL_LISTS))
@pytest.mark.parametrize("size", [7, 512, 0])
def test_an_honest_url_list_streams_before_its_end(name: str, size: int) -> None:
    """cr4 M1: the stream equals the whole text, and most of it goes before the flush."""
    from fi.alk.harness.hosted_chat_entrypoint import _DeltaCleaner
    from fi.alk.providers.agent import _redact

    text = _URL_LISTS[name]
    size = size or len(text)
    cleaner = _DeltaCleaner()

    streamed = "".join(
        cleaner.feed(text[i : i + size]) for i in range(0, len(text), size)
    )

    assert streamed + cleaner.flush() == _redact(text)
    assert len(streamed) > len(text) // 2


# 16 KiB held in 4-character deltas costs the same for any text it holds, a cut that is walked
# once or one that is walked again on every delta aside; one URL with no breaks is the control.
_HELD_16K = 16 * 1024
_HELD_CONTROL = ("https://a.example/" + "x" * _HELD_16K)[:_HELD_16K]


def test_a_held_cut_is_not_walked_again_on_every_delta() -> None:
    """cr4 M2: while a cut holds, the held text grows by lines it can't cut at; they are walked
    once, not on every delta. R's shape at 16 KiB in 4-character deltas takes at most twice a
    control, counted (`_work`; walked on every delta, about a minute)."""
    held = ("https://hostA\nhttps://hostB" + "\nx" * _HELD_16K)[:_HELD_16K]
    # The cut held at a line that is only a URL's own `://` keeps its place too.
    at_scheme = ("https://hostA/a\nhttps\n://hostB/p\nhttps://c/" + "\nx" * _HELD_16K)[:_HELD_16K]

    work = {name: _work(_feeding(text, 4)) for name, text in (("held", held), ("at_scheme", at_scheme), ("control", _HELD_CONTROL))}

    assert _at_most_twice(work["held"], work["control"]), work
    assert _at_most_twice(work["at_scheme"], work["control"]), work


def test_a_cut_the_userinfo_guard_holds_is_not_walked_again_on_every_delta() -> None:
    """cr4b M2: the other way a cut is held: an @ line before the next URL. The guard path
    keeps the held cut too."""
    held = (
        "https://a.example/\nalice@example.com\nhttps://b.example/" + "\nx" * _HELD_16K
    )[:_HELD_16K]

    work = {"held": _work(_feeding(held, 4)), "control": _work(_feeding(_HELD_CONTROL, 4))}

    assert _at_most_twice(work["held"], work["control"]), work


@pytest.mark.parametrize("size", [7, 512, 0])
def test_a_cut_held_by_an_at_line_is_released_by_the_url_lines_after_it(
    size: int,
) -> None:
    """cr4b M2: a long URL, an email line, then 800 URL lines (24,844 joined). The cut the
    @ line holds moves on with the URL starts after it: the list streams as stored, not as
    `[redacted]`, at every size (a held cut that stays put past a later start fails at 7)."""
    from fi.alk.providers.agent import _redact

    text = (
        _LONG_URL
        + "\nalice@example.com\nhttps://c.example/z"
        + "".join(f"\nhttps://h{i}.example.com/p" for i in range(800))
    )
    step = size or len(text)

    events = _events_of([text[i : i + step] for i in range(0, len(text), step)])

    assert "".join(events).strip() == _redact(text.strip())
    assert sum(len(event) for event in events[:-1]) > len(text) // 2


def test_tab_split_lines_are_cut_without_one_call_blocking() -> None:
    """cr4b H3: a URL whose lines are split by tabs, then a :// that moves the cut, at 256 KiB
    and 1 MiB in 4 KiB deltas. No call costs more at 1 MiB than at 256 KiB (counted, `_work`:
    a search back to the held text's start for every line took 2 s at 1 MiB, 9 s at 2), and
    the held text, breaks counted, stays within the hard bound."""
    from fi.alk.harness.hosted_chat_entrypoint import _HOLD_HARD, _DeltaCleaner

    run = 128

    def costliest(size: int) -> tuple[int, int]:
        text = "https://a.example/@x" + ("\t" * run + "x") * (size // (run + 1)) + "://b"
        cleaner = _DeltaCleaner()
        most = 0
        calls = []
        for i in range(0, len(text), 4096):
            calls.append(_work(lambda at=i: cleaner.feed(text[at : at + 4096])))
            most = max(most, len(cleaner.held))
        cleaner.flush()
        assert most <= _HOLD_HARD + 4096
        return max(one[0] for one in calls), max(one[1] for one in calls)

    small, big = costliest(256 * 1024), costliest(1024 * 1024)

    assert big[0] <= small[0] + small[0] // 4 and big[1] <= small[1] + small[1] // 4, (small, big)


def test_the_walk_over_tab_split_lines_costs_each_line_its_own_length() -> None:
    """cr4b H3: `_line_cut` on 1 MiB of tab-split lines, with the cut on the first, costs at
    most twice the same on newline-split lines (counted, `_work`; searching back for every
    line took 2 s)."""
    from fi.alk.harness.hosted_chat_entrypoint import _URL_BREAKS, _DeltaCleaner

    run = 128

    def cost(unit: str) -> tuple[int, int]:
        raw = "https://a.example/@x" + unit * (1024 * 1024 // (run + 1)) + "://b"
        return _work(lambda: _DeltaCleaner()._line_cut(raw, raw.translate(_URL_BREAKS), 0))

    tabs, lines = cost("\t" * run + "x"), cost("\n" * run + "x")

    assert _at_most_twice(tabs, lines), (tabs, lines)


def test_a_name_its_equals_and_its_value_on_three_lines_past_n_is_a_named_limit() -> (
    None
):
    """cr4 M3, a named limit: before prose and past N, a name, its `=` and its value each on a
    line of its own, then a URL line. No cut keeps all three lines with the name: the value
    streams joined onto the URL's scheme, lower-cased, where the whole text masks it. The
    stream is pinned as it is, at every size."""
    text = _LONG_URL + "\ntoken\t=\tZq8wYv3Lp9Kd2xT\nhttps://c.example/z"
    for size in (1, 7, 512, len(text)):
        events = _events_of([text[i : i + size] for i in range(0, len(text), size)])
        assert "".join(events) == (
            _LONG_URL + "token=zq8wyv3lp9kd2xthttps://c.example/z"
        ), size


# -- TH-9500 change review r5 (cr5): the offset sweeps as tests -------------------------------------

# Three rounds of hand-picked rows each passed and then failed the next offset class a sweep
# found. So each class is swept here: a break at every offset after the ://, or at every place
# the input has one, and the rule is the one chat has: the stream, joined, is the stored message
# (`_redact(reply.strip())`), and no event holds the secret, compared lower-cased. A sweep that
# ran fewer cases than it should have, or whose check was taken out, fails on its count.
_SWEEP_BREAKS = {"n": "\n", "t": "\t", "rn": "\r\n"}
_SWEEP_GRAFANA = "\n".join(
    f"https://grafana.example.com/d/service-{i}/latency" for i in range(90)
)
# (url, the tail of the password that must never stream)
_SWEEP_URLS = {
    "1b": ("postgres://admin:Xk9/Qp+Zr8@db.example.com:5432/app", "qp+zr"),
    "r1": ("postgres://admin:S3cretPw9x@db.example.com/app", "cretp"),
    "r1-nouser": ("redis://:S3cretPw9x@cache.internal:6379/0", "cretp"),
    "1b-at": ("postgres://admin:P@ss/Xk9@db.example.com:5432/app", "ss/xk"),
    "1b-ash": ("redis://:p@w/x9@cache.internal:6379/0", "w/x9"),
    "1b-pass": ("postgres://admin:Pass@w/x9@db.example.com/app", "w/x9"),
}
_SWEEP_TAILS = ("\nhttps://c.example/z", "https://c.example/z")


def _swept(cases, size: int) -> tuple[int, list[str], int]:
    """(cases held, the ones that were not, cases skipped) over `cases` of (label, text,
    secret): each streamed in deltas of `size`. A case whose stored message keeps the secret is
    skipped: that is the base cleaner's, not the stream's."""
    from fi.alk.providers.agent import _redact

    held, bad, skipped = 0, [], 0
    for label, text, secret in cases:
        whole = _redact(text.strip())
        if secret in whole.lower():
            skipped += 1
            continue
        events = _events_of([text[i : i + size] for i in range(0, len(text), size)])
        joined = "".join(events)
        leak = any(secret in event.lower() for event in events)
        if leak or joined.strip() != whole:
            bad.append(f"{label}: {'leak' if leak else 'unequal'}")
        else:
            held += 1
    return held, bad, skipped


def _assert_swept(cases, size: int, at_least: int) -> None:
    held, bad, skipped = _swept(cases, size)
    assert not bad, f"{len(bad)} of {held + len(bad)}: {bad[:6]}"
    # Every case is held or bad, so an emptied sweep, or a check taken out, changes this.
    assert held >= at_least, f"swept {held}, skipped {skipped}"


def test_a_sweep_reports_a_leak_and_an_unequal_stream(monkeypatch) -> None:
    """The sweeps' own check, on streams made to fail it: a sweep that cannot see a leak or a
    difference would pass on any tree."""
    import sys

    here = sys.modules[__name__]
    case = [("c", "See https://h.example/p now", "zzzzz")]

    monkeypatch.setattr(
        here, "_events_of", lambda deltas: ["See https://h.example/p now"]
    )
    assert _swept(case, 5) == (1, [], 0)
    monkeypatch.setattr(
        here, "_events_of", lambda deltas: ["See https://h.example/p ZZZZZ"]
    )
    assert _swept(case, 5) == (0, ["c: leak"], 0)
    monkeypatch.setattr(
        here, "_events_of", lambda deltas: ["See https://h.example/q now"]
    )
    assert _swept(case, 5) == (0, ["c: unequal"], 0)
    # The base cleaner's own miss is no stream's: skipped, not held.
    assert _swept([("k", "See zzzzz now", "zzzzz")], 5) == (0, [], 1)


def _url_sweep(size: int, brk: str):
    """A credentialed URL after a long URL, with the break at every offset after its ://."""
    # One delta per character over the long URL alone keeps the 1-character run short.
    prefixes = (_LONG_URL,) if size == 1 else (_LONG_URL, _SWEEP_GRAFANA)
    tails = _SWEEP_TAILS[:1] if size == 1 else _SWEEP_TAILS
    for pn, prefix in enumerate(prefixes):
        for name, (url, secret) in _SWEEP_URLS.items():
            for k in range(url.index("://") + 3, len(url) + 1):
                for tn, tail in enumerate(tails):
                    text = prefix + "\n" + url[:k] + brk + url[k:] + tail
                    yield f"{name}/{pn}/{k}/{tn}", text, secret


@pytest.mark.parametrize("brk", list(_SWEEP_BREAKS))
@pytest.mark.parametrize("size", [1, 7, 64, 512])
def test_a_credentialed_url_broken_at_any_offset_past_n_streams_as_stored(
    size: int, brk: str
) -> None:
    """cr4b H1, H2: U's sweep. After a long URL (or a URL list), a credentialed URL with a
    break at every offset from just after its :// to its end, before and after its @, inside its
    host, and before its port."""
    _assert_swept(_url_sweep(size, _SWEEP_BREAKS[brk]), size, 215 if size == 1 else 860)


def _rule_1b_sweep(brk: str):
    """R's: a rule 1b password (it holds a /) broken after each of its characters."""
    for pn, prefix in enumerate((_LONG_URL, _SWEEP_GRAFANA)):
        for password in ("Xk9/Qp+Zr8", "Xk9/Qp+Zr8Wv5Ty", "ab/cdEFgh12"):
            for k in range(1, len(password) + 1):
                for tn, tail in enumerate(
                    ("\nhttps://c.example/z", "https://c.example/z")
                ):
                    text = (
                        prefix
                        + "\npostgres://admin:"
                        + password[:k]
                        + brk
                        + password[k:]
                        + "@db.example.com:5432/app"
                        + tail
                    )
                    yield (
                        f"{pn}/{password}/{k}/{tn}",
                        text,
                        password.split("/")[1][:5].lower(),
                    )


@pytest.mark.parametrize("brk", list(_SWEEP_BREAKS))
@pytest.mark.parametrize("size", [1, 7, 64, 512])
def test_a_rule_1b_password_broken_at_any_offset_past_n_streams_as_stored(
    size: int, brk: str
) -> None:
    """cr4 H1: R's sweep, a break after each character of a password that holds a /."""
    _assert_swept(_rule_1b_sweep(_SWEEP_BREAKS[brk]), size, 144)


def _dodge_cases(brk: str):
    """Every :// held is broken by a line break, so the guard that looks for one finds none
    (cr4b H2), and rule 1b passwords broken after the @ or inside the host (cr4b H1)."""
    long = _LONG_URL + "/"
    z = "https://c.example/" + "z" * 4100
    cases = {
        "a :/ break /": (
            long + "\npostgres:/\n/admin:Xk9/Qp+Zr\n8@db.example.com:5432/app\n" + z,
            "qp+zr",
        ),
        "b : break //": (
            long + "\npostgres:\n//admin:Xk9/Qp+Zr\n8@db.example.com:5432/app\n" + z,
            "qp+zr",
        ),
        "c :/ break /, P@ss/Xk9@": (
            long + "\npostgres:/\n/admin:P@ss/Xk9@\ndb.example.com:5432/app\n" + z,
            "ss/xk9",
        ),
        "d pw broken twice": (
            long + "\npostgres:/\n/admin:Xk9/Qp\n+Zr\n8@db.example.com:5432/app\n" + z,
            "qp+zr",
        ),
        "e control, :// whole": (
            long + "\npostgres://admin:Xk9/Qp+Zr\n8@db.example.com:5432/app\n" + z,
            "qp+zr",
        ),
    }
    long_url = _LONG_URL
    other = "https://c.example/z"
    h123 = {
        "H1 broken after the path's @": (
            long_url
            + "\npostgres://admin:P@ss/Xk9@\ndb.example.com:5432/app\n"
            + other,
            "ss/xk9",
        ),
        "H1 addendum shape, port in password": (
            long_url + "\npostgres://admin:P@ss:99/Xk9@\ndb.example.com/app\n" + other,
            "ss:99/xk9",
        ),
        "H1 redis 1b, glued URL after": (
            long_url + "\nredis://:p@w/x9@\ncache.internal:6379/0" + other,
            "w/x9",
        ),
        "H1 broken inside the host": (
            long_url
            + "\npostgres://admin:P@ss/Xk9@db.\nexample.com:5432/app\n"
            + other,
            "ss/xk9",
        ),
        "H1 control, under N": (
            "https://h.example/p\npostgres://admin:P@ss/Xk9@\ndb.example.com:5432/app\n"
            + other,
            "ss/xk9",
        ),
        "H2 :/ break /, password broken": (
            long_url
            + "/\npostgres:/\n/admin:Xk9/Qp+Zr\n8@db.example.com:5432/app\nhttps://c.example/"
            + "z" * 4100,
            "qp+zr",
        ),
        "H2 control, :// whole": (
            long_url
            + "/\npostgres://admin:Xk9/Qp+Zr\n8@db.example.com:5432/app\nhttps://c.example/"
            + "z" * 4100,
            "qp+zr",
        ),
    }
    for name, (text, secret) in {**cases, **h123}.items():
        yield name, text.replace("\n", brk), secret


@pytest.mark.parametrize("brk", list(_SWEEP_BREAKS))
@pytest.mark.parametrize("size", [1, 7, 64, 512])
def test_a_url_whose_own_scheme_or_host_is_broken_past_n_streams_as_stored(
    size: int, brk: str
) -> None:
    """cr4b H1, H2: the guard may not depend on a :// being whole in the text held, nor on the
    break falling in a place that leaves the password's host on the next line."""
    _assert_swept(_dodge_cases(_SWEEP_BREAKS[brk]), size, 12)


def _honest_lists() -> dict[str, str]:
    def alt(n: int, a: str, b: str) -> str:
        return "\n".join(a.format(i=i) + "\n" + b.format(i=i) for i in range(n))

    return {
        "github + email x300": alt(
            300, "https://github.com/user{i}", "user{i}@example.com"
        ),
        "email + github x300": "https://example.com/team\n"
        + "\n".join(
            f"user{i}@example.com\nhttps://github.com/user{i}" for i in range(300)
        ),
        "url + git@ x300": alt(
            300,
            "https://gitlab.example.com/org/repo{i}",
            "git@gitlab.example.com:org/repo{i}.git",
        ),
        "url + mailto x300": alt(
            300, "https://example.com/people/p{i}", "mailto:p{i}@example.com"
        ),
        "url + @mention x400": alt(
            400, "https://github.com/org/repo{i}/pull/{i}", "@reviewer{i}"
        ),
        "url + img@sha256 x150": alt(
            150,
            "https://hub.docker.com/r/org/img{i}",
            "org/img{i}@sha256:" + "ab12" * 16,
        ),
        "medium /@user x500": "\n".join(
            f"https://medium.com/@writer{i}" for i in range(500)
        ),
        "npm /@scope/pkg x500": "\n".join(
            f"https://www.npmjs.com/package/@scope{i}/pkg" for i in range(500)
        ),
        "control: github only x600": "\n".join(
            f"https://github.com/user{i}" for i in range(600)
        ),
    }


# The lists that stream: an @ in a URL's own path or a /@ segment is no userinfo.
_STREAMING_LISTS = (
    "medium /@user x500",
    "npm /@scope/pkg x500",
    "control: github only x600",
)
# cr4b M1, a named limit: an @ on the line before a URL could be the end of a userinfo, and the
# cut after it can't tell, so the held text isn't cut while a later URL follows an @ line. Past
# _HOLD_HARD it is sent as `[redacted]` and the rest of the token is dropped; short of it,
# nothing goes before the flush. (Holding only while rule 1 finds a userinfo that would cross
# the cut was tried: rule 1 is the cross-whitespace rule, and the plain userinfo of a URL on one
# line isn't its span, so it let passwords through.) The raw text is counted toward the bound,
# breaks too, so a list of about 16,000 joined characters with a break per URL is past it.
_AT_LINE_LISTS_REDACTED = (
    "url + git@ x300",
    "url + @mention x400",
    "url + img@sha256 x150",
    "url + mailto x300",
)
_AT_LINE_LISTS_HELD = ("github + email x300", "email + github x300")


def _fed(text: str, size: int) -> tuple[str, str]:
    """What the stream sends before the flush, and what the flush sends."""
    from fi.alk.harness.hosted_chat_entrypoint import _DeltaCleaner

    cleaner = _DeltaCleaner()
    sent = "".join(cleaner.feed(text[i : i + size]) for i in range(0, len(text), size))
    return sent, cleaner.flush()


@pytest.mark.parametrize("size", [7, 512, 0])
def test_an_honest_url_list_streams_as_stored_and_before_its_end(size: int) -> None:
    """URL-only lists past _HOLD_SOFT joined with an @ in a path: the stream is the stored
    message, and most of it goes before the flush."""
    from fi.alk.providers.agent import _redact

    lists = _honest_lists()
    for name in _STREAMING_LISTS:
        text = lists[name]
        sent, flushed = _fed(text, size or len(text))
        assert (sent + flushed).strip() == _redact(text.strip()), name
        assert len(sent) > len(text) // 2, name
    assert (
        len(_STREAMING_LISTS) + len(_AT_LINE_LISTS_REDACTED) + len(_AT_LINE_LISTS_HELD)
        == 9
    )
    assert len(lists) == 9


@pytest.mark.parametrize("size", [7, 512, 0])
def test_an_honest_url_list_with_an_at_line_before_each_url_is_a_named_limit(
    size: int,
) -> None:
    """cr4b M1, a named limit: pinned as it is, so that a change to it shows."""
    from fi.alk.providers.agent import _redact

    lists = _honest_lists()
    for name in _AT_LINE_LISTS_REDACTED + _AT_LINE_LISTS_HELD:
        text = lists[name]
        sent, flushed = _fed(text, size or len(text))
        if name in _AT_LINE_LISTS_REDACTED:
            assert sent + flushed == "[redacted]", name
        else:
            assert sent == "", name
            assert flushed.strip() == _redact(text.strip()), name


# -- TH-9500 change review r5, H1: a break just before a credentialed URL's own :// -----------------
_PRE_SCHEME_URLS = {
    "1b": ("postgres://admin:Xk9/Qp+Zr8@db.example.com:5432/app", "qp+zr"),
    "1b-at": ("postgres://admin:P@ss/Xk9@db.example.com:5432/app", "ss/xk"),
    "1b-port": ("postgres://admin:P@ss:99/Xk9@db.example.com/app", "ss:99"),
    "1b-ash": ("redis://:p@w/x9@cache.internal:6379/0", "w/x9"),
    "r1": ("postgres://admin:S3cretPw9x@db.example.com/app", "cretp"),
}


def _pre_scheme_cases():
    for name, (url, secret) in _PRE_SCHEME_URLS.items():
        at = url.index("://")
        for kind, brk in _SWEEP_BREAKS.items():
            text = _LONG_URL + "\n" + url[:at] + brk + url[at:] + "\nhttps://c.example/z"
            yield f"{name}/{kind}", text, secret


@pytest.mark.parametrize("size", [1, 7, 64, 512, 0], ids=lambda size: f"size_{size or 'whole'}")
def test_a_credentialed_url_broken_just_before_its_scheme_past_n_streams_as_stored(size) -> None:
    """Past N before prose, the line cut can fall between a URL's scheme and its own ://, where
    the text after the cut still holds the userinfo. Each of 5 URLs × 3 breaks streams equal to
    the stored message, with no part of its password in any event."""
    cases = list(_pre_scheme_cases())
    assert len(cases) == 15
    if size == 0:
        held = sum(_swept([case], len(case[1]))[0] for case in cases)
        bad = [b for case in cases for b in _swept([case], len(case[1]))[1]]
        assert not bad, bad
        assert held == len(cases)
        return
    _assert_swept(cases, size, at_least=len(cases))


@pytest.mark.parametrize("size", [1, 7, 64])
def test_a_scheme_line_then_a_lone_colon_line_past_n_streams_as_stored(size) -> None:
    """The scheme, its `:` and its `//` on three lines, with a password holding `://` and an @
    on a line of its own: the cut must not fall between the scheme and its `://`."""
    text = (
        _LONG_URL
        + "\npostgres\n:\n//admin:S3cretPw9x/a://b\n@\ndb.example.com/app\nhttps://c.example/z"
    )
    _assert_swept([("scheme, :, //", text, "s3cretpw9x")], size, at_least=1)


# -- What the builder and coordinator write down leaves cleaned ----------------------------------

_PW_URL = "postgres://svc:Zq9fakePw41@db.internal/app"
_NAMED = "DB_PASSWORD=hunter2"
_PLANTED = ("Zq9fakePw41", "hunter2")


def _planted_in(value) -> list[str]:
    body = json.dumps(value, ensure_ascii=False)
    return [one for one in _PLANTED if one in body]


class KeepingClient(BuilderClient):
    """A client that remembers what it was asked to send, and answers loads from it."""

    def __init__(self):
        super().__init__()
        self.turn_context = {
            **self.capabilities.turn_context,
            "capabilities": {"control_only": True},
        }
        self.sessions: list[tuple[dict, list]] = []
        self.adjusted: list[str] = []

    async def append_session(self, key, entries):
        self.sessions.append((key, entries))

    async def load_session(self, key):
        for kept_key, entries in reversed(self.sessions):
            if kept_key == key:
                return {"entries": entries}
        return {"entries": []}

    async def adjust(self, instruction, target_stage="", scenario_delta=0):
        self.adjusted.append(instruction)
        return {"queued": True}


def _server_tool(server, name):
    return next(one for one in server.tools if one.name == name)


def test_a_remembered_note_loses_credentials_before_the_ledger_keeps_it(
    tmp_path, monkeypatch
):
    client = KeepingClient()
    runtime = _runtime(tmp_path, client, monkeypatch)
    remember = _server_tool(runtime._builder_platform_server(), "remember")

    reply = asyncio.run(
        remember.handler(
            {
                "kind": "fact",
                "note": f"the db is {_PW_URL}; {_NAMED}; the agent is called demo",
            }
        )
    )

    ledger = json.loads((tmp_path / ".futureagi-ledger.json").read_text())
    assert _planted_in(ledger) == []
    assert _planted_in([entries for _, entries in client.sessions]) == []
    assert _planted_in(reply) == []
    assert "the agent is called demo" in ledger["notes"][0]["note"]


def test_the_note_that_finishes_a_build_loses_credentials_where_it_is_written(
    tmp_path, monkeypatch
):
    from fi.alk.harness import builder, scenario_tools
    from fi.alk.harness.scenario import Scenario

    client = KeepingClient()
    runtime = _runtime(tmp_path, client, monkeypatch)
    monkeypatch.setattr(runtime, "_what_exists", lambda: (True, True))
    monkeypatch.setattr(runtime, "_after_saved", lambda **kwargs: None)
    monkeypatch.setattr(
        scenario_tools, "load_scenarios", lambda path: [Scenario(name="one")]
    )
    monkeypatch.setattr(builder, "suite_health", lambda *args, **kwargs: [])
    finish = _server_tool(runtime._builder_platform_server(), "finish_build")

    done = asyncio.run(
        finish.handler({"note": f"seeded from {_PW_URL}, {_NAMED}. Ready."})
    )

    assert not done.get("is_error"), done
    written = json.loads((tmp_path / ".futureagi-build-finished.json").read_text())
    assert _planted_in(written) == []
    assert "Ready." in written["note"]
    assert written["scenarios"] == 1


def test_an_adjustment_request_loses_credentials_before_it_is_sent(
    tmp_path, monkeypatch
):
    client = KeepingClient()
    runtime = _runtime(tmp_path, client, monkeypatch)
    adjust = _server_tool(runtime._control_server(), "request_adjustment")

    asyncio.run(
        adjust.handler(
            {"instruction": f"Point the fixtures at {_PW_URL} and use {_NAMED}"}
        )
    )

    assert len(client.adjusted) == 1
    assert _planted_in(client.adjusted) == []
    assert "Point the fixtures at" in client.adjusted[0]


def _ask_once(runtime, question, options):
    runtime.stopping.set()
    asyncio.run(
        runtime._ask(
            "AskUserQuestion", {"question": question, "options": options}, None
        )
    )


def test_the_coordinators_saved_state_carries_the_pending_question_cleaned(
    tmp_path, monkeypatch
):
    client = KeepingClient()
    runtime = _runtime(tmp_path, client, monkeypatch)
    question = f"Should I keep using {_PW_URL}?"
    options = [f"keep it ({_NAMED})", "drop it"]

    _ask_once(runtime, question, options)

    state = [
        entries[-1]
        for key, entries in client.sessions
        if key["project_key"] == "futureagi-coordinator-state"
    ][-1]
    sent = state["files"][".futureagi-pending-question.json"]
    assert _planted_in(state) == []
    assert sent["question"].startswith("Should I keep using ")
    assert sent["options"][1] == "drop it"
    # The workspace keeps what was asked, as written.
    local = json.loads((tmp_path / ".futureagi-pending-question.json").read_text())
    assert local["question"] == question and local["options"] == options


def test_a_restored_pending_question_still_matches_the_question_asked_again(
    tmp_path, monkeypatch
):
    client = KeepingClient()
    (tmp_path / "one").mkdir()
    runtime = _runtime(tmp_path / "one", client, monkeypatch)
    question = f"Should I keep using {_PW_URL}?"
    options = [f"keep it ({_NAMED})", "drop it"]
    _ask_once(runtime, question, options)
    asked = next(one for one in client.events if one["kind"] == "question_requested")[
        "message_id"
    ]

    (tmp_path / "two").mkdir()
    resumed = _runtime(tmp_path / "two", client, monkeypatch)
    asyncio.run(resumed._restore_coordinator_state())
    restored = json.loads(
        (tmp_path / "two" / ".futureagi-pending-question.json").read_text()
    )
    assert _planted_in(restored) == []
    _ask_once(resumed, question, options)

    again = [one for one in client.events if one["kind"] == "question_requested"][-1][
        "message_id"
    ]
    assert restored["message_id"] == asked
    assert again == asked


def test_a_resubmitted_scenario_is_not_a_change_because_the_saved_copy_was_cleaned(
    tmp_path, monkeypatch
):
    from fi.alk.harness.folder import saved_document
    from fi.alk.harness.scenario import Scenario

    key = "ghp_" + "aB3dE5gH7jK9mN1pQ3sT5vX7zA9cE1gI3kM5"
    runtime = _runtime(tmp_path, BuilderClient(), monkeypatch)
    raw = {
        "name": "one",
        "scenario_key": "one",
        "instruction": f"ask for a refund, quoting {key}",
        "use_case": "refunds",
        "persona": {
            "name": "Ana",
            "personality": f"calm, mentions {key}",
            "accent": "American",
        },
    }
    # As an earlier kit saved it: this one refuses to write a key the run would replay.
    saved = tmp_path / "scenarios" / "one" / "scenario.json"
    saved.write_text(json.dumps(saved_document(Scenario.model_validate(raw))))
    assert key not in saved.read_text()

    assert not runtime._changes_situation(raw)
    assert not runtime._changes_meaning(raw)
    assert runtime._changes_situation({**raw, "instruction": "ask for a cancellation"})
    assert runtime._changes_meaning({**raw, "instruction": "ask for a cancellation"})


_R5_STREAM_SHAPES = {
    "bare // starts": " //a:b ",
    "bare // after =": "=//a:b",
    "bearer words": "bearer ",
    "basic then a run": "basic " + "a" * 15 + " ",
    "escaped starts": "\\nsk-\\tAKIA ",
    "runs words": "https://u:a b c d ",
    "fragment words": "https://x.com #a&b=c ",
    "curl words": "curl ",
    "curl -u words": "curl -u a:b ",
    "nested JSON words": '{\\"password\\": \\"a1 b\\"} ',
    "header words": "authorization: token ",
    "header then a value": "authorization: token " + "a1" * 8 + " ",
    "bare // after (": "(//a:b ",
    "bare // with @": " //a:p@q ",
}


@pytest.mark.parametrize("shape", list(_R5_STREAM_SHAPES))
def test_the_round_five_seams_stay_linear_over_many_deltas(shape: str) -> None:
    """The candidates the stream holds for a bare //, bearer and basic, in 1 KiB deltas: 256 KiB
    costs at most five times the work of 64 KiB (counted, `_work`; a quadratic hold took
    minutes at 1 MiB)."""
    unit = _R5_STREAM_SHAPES[shape]

    def text(size: int) -> str:
        return (unit * (size // len(unit) + 1))[:size]

    assert _grows_linearly(text, 64 * 1024, 1024) == {}


def test_a_question_nobody_answers_reaches_the_claude_cli_as_a_permission_result(
    tmp_path, monkeypatch
):
    from claude_agent_sdk.types import PermissionResultDeny

    # For the Claude CLI the ask callback is its permission callback, which must return a
    # permission result; a plain dict there is a TypeError inside the SDK.
    runtime = _runtime(tmp_path, BuilderClient(), monkeypatch)
    runtime.backend_name = "claude"

    runtime._from_platform = True
    question = {"questions": [{"question": "Which?", "options": [{"label": "A"}]}]}
    nobody = asyncio.run(runtime._ask("AskUserQuestion", question, None))
    assert isinstance(nobody, PermissionResultDeny)
    assert "Nobody answers" in nobody.message

    runtime._from_platform = False
    runtime.stopping.set()
    stopped = asyncio.run(runtime._ask("AskUserQuestion", question, None))
    assert isinstance(stopped, PermissionResultDeny)
    assert "stopped" in stopped.message

    # The kit's own confirmation asks without the CLI's question shape and reads a tool result.
    runtime._from_platform = True
    confirm = asyncio.run(runtime._ask("submit_scenario", {"question": "Confirm?"}, None))
    assert "Nobody answers" in confirm["content"][0]["text"]


def test_actor_changes_wait_for_a_yes_and_change_what_a_scenario_tests(
    tmp_path, monkeypatch
):
    from fi.alk.harness.backends import ToolSpec
    from fi.alk.harness.hosted_chat_entrypoint import _CONFIRM

    runtime = _runtime(tmp_path, BuilderClient(), monkeypatch)
    (tmp_path / "scenarios" / "one" / "scenario.json").write_text(
        json.dumps({"name": "one", "instruction": "ask for a refund"})
    )
    ran, asked, answers = [], [], ["No", _CONFIRM, "No"]

    async def handler(args):
        ran.append(args)
        return {"content": [{"type": "text", "text": "kept"}]}

    async def ask(tool, payload, context):
        asked.append(tool)
        return {"content": [{"type": "text", "text": answers.pop(0)}]}

    runtime._ask = ask
    add, drop, submit = (
        runtime._confirmed(ToolSpec(name, "", {}, handler))
        for name in ("add_actor", "drop_actor", "submit_scenario")
    )
    friend = {
        "name": "one",
        "instruction": "ask for a refund",
        "actors": [{"id": "friend"}],
    }
    assert asyncio.run(add.handler({"id": "friend"}))["is_error"] is True
    assert asyncio.run(drop.handler({"id": "friend"})).get("is_error") is None
    assert asyncio.run(submit.handler(friend))["is_error"] is True
    assert asked == ["add_actor", "drop_actor", "submit_scenario"]
    assert ran == [{"id": "friend"}]
    assert runtime._changes_situation(friend)


def test_a_change_to_a_scenario_s_world_actors_waits_for_a_yes_and_no_repair_makes_it(
    tmp_path, monkeypatch
):
    from fi.alk.harness.backends import ToolSpec

    runtime = _runtime(tmp_path, BuilderClient(), monkeypatch)
    (tmp_path / "scenarios" / "one" / "scenario.json").write_text(
        json.dumps({"name": "one", "instruction": "ask for a refund"})
    )
    acted = {
        "name": "one",
        "instruction": "ask for a refund",
        "actors": [{"id": "reviewer", "actions": []}],
    }
    assert runtime._changes_situation(acted) and runtime._changes_meaning(acted)
    ran, asked = [], []

    async def handler(args):
        ran.append(args)
        return {"content": [{"type": "text", "text": "kept"}]}

    async def ask(tool, payload, context):
        asked.append(tool)
        return {"content": [{"type": "text", "text": "No"}]}

    runtime._ask = ask
    submit = runtime._confirmed(ToolSpec("submit_scenario", "", {}, handler))
    assert asyncio.run(submit.handler(acted))["is_error"] is True
    assert (asked, ran) == (["submit_scenario"], [])


def test_the_world_offers_only_actions_an_actor_can_send():
    from fi.alk.harness.actors import world_action_names

    contract = {
        "tool_entrypoints": [
            {"tool": "read", "endpoint": "records/read"},
            {"tool": "approve", "endpoint": "/records/approve", "method": "post"},
            {"tool": "look", "endpoint": "records/look", "method": "GET"},
            {
                "tool": "cancel",
                "endpoint": "records/{record_id}/cancel",
                "method": "POST",
            },
            {"tool": "local", "endpoint": ""},
        ]
    }
    assert world_action_names(contract) == ["records.approve", "records.read"]


def test_the_build_adds_actors_without_asking_and_never_drops_one(
    tmp_path, monkeypatch
):
    from fi.alk.harness.backends import ToolSpec

    runtime = _runtime(tmp_path, BuilderClient(), monkeypatch)
    ran = []

    async def handler(args):
        ran.append(args)
        return {"content": [{"type": "text", "text": "kept"}]}

    add, drop = (
        runtime._confirmed(ToolSpec(name, "", {}, handler))
        for name in ("add_actor", "drop_actor")
    )
    runtime._from_platform = True
    assert asyncio.run(add.handler({"id": "friend"})).get("is_error") is None
    dropped = asyncio.run(drop.handler({"id": "friend"}))
    assert dropped["is_error"] is True and "aim_for" in dropped["content"][0]["text"]
    assert ran == [{"id": "friend"}]


def test_stale_pre_run_sessions_are_written_again_before_a_save_seals_the_scenarios(tmp_path, monkeypatch):
    client = BuilderClient()
    runtime = _runtime(tmp_path, client, monkeypatch)
    (tmp_path / "world.sqlite").write_bytes(b"before")
    runtime._mint_published()
    order = []

    async def refresh(root, write=None):
        order.append(("refresh", root))
        return []

    monkeypatch.setattr("fi.alk.harness.pre_run.refresh_stale", refresh)
    monkeypatch.setattr("fi.alk.harness.bundle_author_v2.reseal_scenarios", lambda root: order.append(("reseal", root)))

    (tmp_path / "world.sqlite").write_bytes(b"after")
    asyncio.run(runtime._save_changes())

    assert order == [("refresh", runtime.workspace), ("reseal", runtime.workspace)]


@pytest.mark.parametrize("model_answers", [False, True], ids=["model_fails", "model_answers"])
def test_save_does_not_seal_failed_pre_run_history(tmp_path, monkeypatch, model_answers):
    """A pre-run session its actors' model could not write keeps its last thread: the save is refused, never sealed."""
    from fi.alk.harness.actor_model import ActorModelFailed
    from fi.alk.harness.actors import Actor, ActorList, PreRunSession, save_actors
    from fi.alk.harness.job import ACTORS_SWITCH_ENV, ActorsSwitch

    client = BuilderClient()
    runtime = _runtime(tmp_path, client, monkeypatch)
    runtime._mint_published()
    # This environment's job has actors on, so its cast and their pre-run conversations are saved.
    monkeypatch.setenv(ACTORS_SWITCH_ENV, ActorsSwitch(enabled=True, share=[0.0, 1.0]).model_dump_json())
    save_actors(
        runtime.workspace,
        ActorList(actors=[Actor(id="priya", name="Priya", play="live", permitted_actions=["slack.post"])]),
    )
    session = PreRunSession(
        actors=["priya"],
        where={"action": "slack.post", "arguments": {"channel": "#leads"}},
        about="Acme wants 20%",
    )
    folder = runtime.workspace / "scenarios" / "acme"
    folder.mkdir(parents=True)
    stored = json.dumps({"name": "acme", "pre_run": [session.model_dump(mode="json")]})
    (folder / "scenario.json").write_text(stored)
    lines = []

    async def write(brief, actor):
        lines.append(actor.id)
        if not model_answers:
            raise ActorModelFailed("model route answered 429")
        return '{"text": "20% for Acme?"}' if len(lines) == 1 else '{"text": null}'

    monkeypatch.setattr("fi.alk.harness.pre_run._model_writer", lambda model: write)
    sealed = []
    monkeypatch.setattr("fi.alk.harness.bundle_author_v2.reseal_scenarios", lambda root: sealed.append(root))

    result = asyncio.run(runtime._save_changes())

    if model_answers:
        assert result["applied"] is True
        assert sealed == [runtime.workspace]
        thread = json.loads((folder / "scenario.json").read_text())["pre_run"][0]["thread"]
        assert [one["arguments"]["text"] for one in thread] == ["20% for Acme?"]
    else:
        assert result["applied"] is False and result["code"] == "reseal_failed"
        assert sealed == []
        assert client.published == []
        assert (folder / "scenario.json").read_text() == stored


def test_a_change_waiting_on_the_person_asks_to_be_answered_with_an_option(tmp_path, monkeypatch):
    from fi.alk.harness.hosted_chat_entrypoint import _CONFIRM

    runtime, guarded, _ran, _offered = _guarded_refund_changes(tmp_path, monkeypatch, lambda asked: _CONFIRM)
    asked = []

    async def ask(tool, payload, context):
        asked.append(payload)
        return {"content": [{"type": "text", "text": _CONFIRM}]}

    runtime._ask = ask
    asyncio.run(guarded("edit_scenario")({"scenario_key": "one", "instruction": "ask for an exchange"}))

    assert [one.get("options_only") for one in asked] == [True]


def _cited_suite(tmp_path):
    """Two cases: one cites the refund-window rule, the other the item cap."""
    from test_nudge_turn import _edit_scenario, _suite

    from fi.alk.harness.contract import write_contract

    root = _suite(tmp_path, "adds-a-big-mac", "adds-one-big-mac")
    contract = builder.contract_of(root)
    contract.hard_constraints = ["Refund only within 30 days of delivery.", "Never sell more than 130 items."]
    write_contract(contract, root)
    _edit_scenario(
        root,
        "adds-a-big-mac",
        use_case="Refuse a refund past the window",
        branch="an order delivered 31 days ago",
        sources=[{"kind": "rule", "ref": "rule:0", "quote": "within 30 days of delivery"}],
    )
    _edit_scenario(
        root, "adds-one-big-mac", sources=[{"kind": "rule", "ref": "rule:1", "quote": "more than 130 items"}]
    )
    return root, builder.contract_of(root)


def _key(root, name):
    from fi.alk.harness.scenario_tools import load_scenarios

    return next(one.scenario_key for one in load_scenarios(root) if one.name == name)


def test_rewording_a_rule_links_the_two_by_id_and_lists_only_the_cases_citing_the_old_one(tmp_path):
    from fi.alk.harness.amend import add_rule
    from fi.alk.harness.contract import rule_id

    root, contract = _cited_suite(tmp_path)
    old, new = "Refund only within 30 days of delivery.", "Refund only within 20 days of delivery."

    done, said = add_rule(contract, root, rule=new, why="policy changed", replaces=rule_id(old))

    assert done, said
    assert contract.hard_constraints == ["Never sell more than 130 items.", new]
    assert [one.model_dump() for one in contract.amendment_records] == [
        {"kind": "rule", "key": rule_id(old), "action": "removed", "previous": "", "replaced_by": rule_id(new),
         "text": old},
        {"kind": "rule", "key": rule_id(new), "action": "added", "previous": rule_id(old), "replaced_by": "",
         "text": new},
    ]
    assert (
        f"{_key(root, 'adds-a-big-mac')}: adds-a-big-mac\n      use case (its group heading): Refuse a refund past "
        "the window" in said
    )
    # Its branch is listed too, and the builder is told to look for the old wording in cases that do not cite it.
    assert "\n      branch: an order delivered 31 days ago" in said and "search the suite for it too" in said
    # Every text that states what the case tests is shown for review, its controls' descriptions included.
    assert "\n      control adds_twice: " in said
    assert "adds-one-big-mac" not in said
    # Saved as records, so a reader never parses the amendment line.
    saved = json.loads((root / "contract.json").read_text(encoding="utf-8"))
    assert saved["amendment_records"][1]["previous"] == rule_id(old)


def test_a_case_citing_a_reworded_rule_stands_on_its_replacement_and_an_orphaned_one_does_not(tmp_path):
    """The live shape: "change the refund window from 14 days to 10 days" was made with add_rule replacing the old
    rule, and every case citing it was then held as citing a source not in the environment."""
    from fi.alk.harness.amend import add_rule, cases_citing_rules_gone, drop_rule
    from fi.alk.harness.grounding import agent_source_root, resolve_sources
    from fi.alk.harness.scenario_tools import load_scenarios

    root, contract = _cited_suite(tmp_path)
    old = "Refund only within 30 days of delivery."
    new = "Refund only within 10 days of delivery."
    done, said = add_rule(contract, root, rule=new, why="the window is 10 days now", replaces=old)
    assert done, said
    # Reworded twice: the source still stands on the rule now held.
    newest = "Refund only within 7 days of delivery."
    done, said = add_rule(contract, root, rule=newest, why="7 days now", replaces=new)
    assert done, said
    by_name = {one.name: one for one in load_scenarios(root)}

    [entry] = resolve_sources(by_name["adds-a-big-mac"], contract, root, agent_source_root(root))

    assert entry["resolved"] is True and contract.hard_constraints[entry["rule_index"]] == newest
    assert cases_citing_rules_gone(root, load_scenarios(root), contract) == []

    # Dropped with nothing in its place, it stays unresolved and listed.
    done, said = drop_rule(contract, root, rule="Never sell more than 130 items.", why="gone", orphan=True)
    assert done, said
    [entry] = resolve_sources(by_name["adds-one-big-mac"], contract, root, agent_source_root(root))
    assert entry["resolved"] is False
    assert cases_citing_rules_gone(root, load_scenarios(root), contract) == [_key(root, "adds-one-big-mac")]


def test_a_case_kept_after_its_rule_was_reworded_cites_the_rule_now_held(tmp_path):
    """Reviewed and kept as it reads, a case went on quoting the old rule's words, so it read Source changed for
    good. Kept, it now cites the rule that replaced it."""
    import asyncio

    from fi.alk.harness.amend import add_rule, review_still_open
    from fi.alk.harness.scenario_tools import load_scenarios, scenario_tools

    root, contract = _cited_suite(tmp_path)
    old, new = "Refund only within 30 days of delivery.", "Refund only within 10 days of delivery."
    done, said = add_rule(contract, root, rule=new, why="the window is 10 days now", replaces=old)
    assert done, said
    key = _key(root, "adds-a-big-mac")
    server, _kept = scenario_tools(contract, root, root, wanted=2)
    edit = {one.name: one.handler for one in server.tools}["edit_scenario"]
    still = review_still_open(root, load_scenarios(root))[key]

    said = asyncio.run(edit({"scenario_key": key, "reviewed": list(still)}))["content"][0]["text"]

    [source] = next(one for one in load_scenarios(root) if one.scenario_key == key).sources
    assert "Kept as reviewed" in said and "now cites the rule that replaced it" in said, said
    assert (source.ref, source.quote) == (f"rule:{contract.hard_constraints.index(new)}", new)
    assert review_still_open(root, load_scenarios(root)).get(key) is None

    # Written again quoting the old words, by any path: kept citing the rule now held.
    stale = [{"kind": "rule", "ref": "rule:0", "quote": "within 30 days of delivery"}]
    said = asyncio.run(edit({"scenario_key": key, "sources": stale, "tests": "the refund window"}))["content"][0]["text"]
    [source] = next(one for one in load_scenarios(root) if one.scenario_key == key).sources
    assert source.quote == new, said


def test_a_rule_dropped_first_is_linked_when_its_rewrite_names_it(tmp_path):
    from fi.alk.harness.amend import add_rule, drop_rule
    from fi.alk.harness.contract import rule_id

    root, contract = _cited_suite(tmp_path)
    old = "Refund only within 30 days of delivery."
    done, said = drop_rule(contract, root, rule=old, why="being reworded", orphan=True)
    assert done and rule_id(old) in said and "adds-a-big-mac" in said

    done, said = add_rule(contract, root, rule="Refund only within 14 days.", why="reworded", replaces=old)
    assert done, said
    removed, added = contract.amendment_records
    assert (removed.action, removed.replaced_by) == ("removed", rule_id("Refund only within 14 days."))
    assert (added.action, added.previous) == ("added", rule_id(old))


def test_a_rule_dropped_and_added_in_one_message_is_never_linked_but_the_reply_names_the_drop(tmp_path):
    from fi.alk.harness.amend import add_rule, begin_turn, drop_rule
    from fi.alk.harness.contract import rule_id

    root, contract = _cited_suite(tmp_path)
    begin_turn(root)
    old = "Refund only within 30 days of delivery."
    drop_rule(contract, root, rule=old, why="gone", orphan=True)
    # An unrelated rule added in the same message: whether it rewords the dropped one is the builder's call.
    done, said = add_rule(contract, root, rule="Never take a card payment over the phone.", why="new")

    assert done and all(not one.replaced_by and not one.previous for one in contract.amendment_records)
    assert f"You dropped {rule_id(old)} earlier in this message" in said
    assert f"replaces {rule_id(old)}" in said and "rest on what changed" not in said
    # A later message does not name it as this message's drop.
    begin_turn(root)
    done, said = add_rule(contract, root, rule="Never sell gift cards.", why="new")
    assert "earlier in this message" not in said


def test_a_cited_rule_is_dropped_only_reworded_or_explicitly_orphaned(tmp_path):
    """The live shape: asked to make a 30-day window 14 days, the builder dropped the rule and added the new one with
    no link, and every case citing it read "A cited source is not in this environment". Dropping a cited rule now
    has to say what becomes of it."""
    from fi.alk.harness.amend import drop_rule
    from fi.alk.harness.contract import rule_id

    root, contract = _cited_suite(tmp_path)
    old, new = "Refund only within 30 days of delivery.", "Refund only within 14 days of delivery."

    done, said = drop_rule(contract, root, rule=old, why="the window is 14 days now")
    assert not done and "1 case(s) cite this rule" in said and "`replaced_by`" in said and "`orphan: true`" in said
    assert old in contract.hard_constraints and contract.amendment_records == []

    # Reworded: linked as add_rule with replaces does it, and the citing case listed for review.
    done, said = drop_rule(contract, root, rule=old, why="the window is 14 days now", replaced_by=new)
    assert done and "adds-a-big-mac" in said
    removed, added = contract.amendment_records
    assert (removed.replaced_by, added.previous) == (rule_id(new), rule_id(old))
    assert old not in contract.hard_constraints and new in contract.hard_constraints


def test_an_orphaned_cited_rule_leaves_its_cases_listed_until_they_are_fixed(tmp_path, monkeypatch):
    from fi.alk.harness.amend import cases_citing_rules_gone, drop_rule
    from fi.alk.harness.scenario_tools import load_scenarios

    root, contract = _cited_suite(tmp_path)
    old = "Refund only within 30 days of delivery."
    assert cases_citing_rules_gone(root, load_scenarios(root), contract) == []
    done, said = drop_rule(contract, root, rule=old, why="the agent no longer has a window", orphan=True)
    assert done and "adds-a-big-mac" in said
    gone = cases_citing_rules_gone(root, load_scenarios(root), contract)
    assert gone == [_key(root, "adds-a-big-mac")]

    # The reply's closing lines list it, as they do a heading left unreviewed.
    runtime = _runtime(tmp_path / "chat", BuilderClient(), monkeypatch)
    runtime.workspace = root
    runtime._suite_here = lambda: load_scenarios(root)  # type: ignore[method-assign]
    line = runtime._review_line()
    assert "1 case(s) cite a rule the agent no longer has: adds-a-big-mac" in line
    assert "add_rule with replaces" in line


def test_a_rule_written_in_a_policy_file_rests_its_cases_on_that_line_only_once_the_line_is_gone(tmp_path):
    from test_nudge_turn import _edit_scenario

    from fi.alk.harness.amend import add_rule, begin_turn, cases_citing_rules_gone, drop_rule
    from fi.alk.harness.contract import RuleSource, write_contract
    from fi.alk.harness.scenario_tools import load_scenarios
    from fi.alk.harness.understand import load as load_contract

    root, contract = _cited_suite(tmp_path)
    old, new = "Refund only within 30 days of delivery.", "Refund only within 25 days of delivery."
    line = "Refunds are accepted within 30 days of delivery."
    policy = root / "knowledge" / "refund-policy.md"
    policy.parent.mkdir(parents=True, exist_ok=True)
    policy.write_text(f"# Refunds\n\n{line}\n")
    contract.rule_sources = [RuleSource(rule=old, file="knowledge/refund-policy.md", quote=line)]
    write_contract(contract, root)
    # The cases cite the policy file, not the rule: one its whole line, one only a part of it.
    _edit_scenario(
        root,
        "adds-a-big-mac",
        sources=[{"kind": "file", "ref": "file:knowledge/refund-policy.md", "quote": "accepted within 30 days"}],
    )
    _edit_scenario(
        root, "adds-one-big-mac", sources=[{"kind": "file", "ref": "file:knowledge/refund-policy.md", "quote": line}]
    )
    begin_turn(root)
    # The line is still in the file, so no case loses its ground: the drop needs neither replaced_by nor orphan.
    done, said = drop_rule(contract, root, rule=old, why="the window changes")
    assert done and "adds-one-big-mac" not in said and "adds-a-big-mac" not in said
    done, said = add_rule(contract, root, rule=new, why="the window is 25 days now", replaces=old)
    assert done, said
    # The reworded rule keeps the line it is written on, saved with the contract.
    saved = load_contract(root)
    assert saved.rule_source(new) == RuleSource(rule=new, file="knowledge/refund-policy.md", quote=line)
    assert cases_citing_rules_gone(root, load_scenarios(root), saved) == []

    # The policy now says 25 days. The reworded rule still stands, so no rule is gone yet.
    policy.write_text("# Refunds\n\nRefunds are accepted within 25 days of delivery.\n")
    assert cases_citing_rules_gone(root, load_scenarios(root), saved) == []
    # Dropped with nothing in its place: the case quoting its line exactly rests on a rule gone; a part never does.
    done, said = drop_rule(saved, root, rule=new, why="no window any more")
    assert not done and "1 case(s) cite this rule" in said
    done, said = drop_rule(saved, root, rule=new, why="no window any more", orphan=True)
    assert done, said
    assert cases_citing_rules_gone(root, load_scenarios(root), saved) == [_key(root, "adds-one-big-mac")]


def test_a_cited_rule_drop_is_refused_only_for_cases_that_lose_their_ground(tmp_path):
    from test_nudge_turn import _edit_scenario

    from fi.alk.harness.amend import cases_citing_rules_gone, drop_rule
    from fi.alk.harness.contract import write_contract
    from fi.alk.harness.scenario_tools import load_scenarios

    root, contract = _cited_suite(tmp_path)
    old = "Refund only within 30 days of delivery."
    # Another rule the agent keeps holds the case's quoted words, so dropping this one leaves the case its ground.
    contract.hard_constraints.append("Exchange only within 30 days of delivery.")
    write_contract(contract, root)
    # A case quoting words no rule ever held, and one quoting nothing, never rest on a dropped rule.
    _edit_scenario(
        root,
        "adds-one-big-mac",
        sources=[{"kind": "rule", "ref": "rule:9", "quote": "never more than two refunds a year"}],
    )

    done, said = drop_rule(contract, root, rule=old, why="the agent no longer refunds")
    assert done, said
    assert cases_citing_rules_gone(root, load_scenarios(root), contract) == []


def test_a_cited_rule_drop_refused_again_and_again_is_counted_like_every_refusal(tmp_path):
    import asyncio

    from fi.alk.harness.scenario_tools import scenario_tools

    root, contract = _cited_suite(tmp_path)
    server, _kept = scenario_tools(contract, root, root, wanted=2)
    drop = {one.name: one.handler for one in server.tools}["drop_rule"]
    asked = {"rule": "Refund only within 30 days of delivery.", "why": "gone"}

    said = [asyncio.run(drop(asked))["content"][0]["text"] for _ in range(3)]

    assert "not removed" in said[0] and "refusal" not in said[0]
    assert "This is refusal 3 of dropping this rule" in said[2]


def test_world_stage_drop_rule_needs_only_the_rule_and_why(tmp_path):
    from fi.alk.harness.world.tools import world_tools

    root, contract = _cited_suite(tmp_path)
    server, _world = world_tools(contract, root)
    [drop] = [one for one in server.tools if one.name == "drop_rule"]

    assert sorted(drop.input_schema["required"]) == ["rule", "why"]


def test_a_rule_source_is_a_file_and_its_line_together(tmp_path):
    from fi.alk.harness.amend import add_rule

    root, contract = _cited_suite(tmp_path)
    done, said = add_rule(contract, root, rule="Never sell gift cards.", why="asked", source_file="knowledge/p.md")
    assert not done and "give both, or neither" in said
    done, said = add_rule(
        contract, root, rule="Never sell gift cards.", why="asked", source_file="knowledge/p.md",
        source_quote="Gift cards are never sold.",
    )
    assert done and contract.rule_source("Never sell gift cards.").quote == "Gift cards are never sold."


def test_a_listed_heading_left_unedited_stays_open_until_edited_or_kept(tmp_path):
    import asyncio

    from fi.alk.harness.amend import add_rule, review_still_open
    from fi.alk.harness.contract import rule_id
    from fi.alk.harness.scenario_tools import load_scenarios, scenario_tools

    root, contract = _cited_suite(tmp_path)
    old, new = "Refund only within 30 days of delivery.", "Refund only within 14 days of delivery."
    done, said = add_rule(contract, root, rule=new, why="window is 14 days", replaces=rule_id(old))
    assert done and "`use_case` is its group's heading" in said
    key = _key(root, "adds-a-big-mac")
    assert "use_case" in review_still_open(root, load_scenarios(root))[key]

    server, kept = scenario_tools(contract, root, root, wanted=2)
    tools = {one.name: one.handler for one in server.tools}
    # The builder rewrote the scenario's other texts but left its group heading as it was.
    still = review_still_open(root, load_scenarios(root))[key]
    assert "use_case" in still
    # Kept explicitly: the heading is right as it reads.
    said = asyncio.run(tools["edit_scenario"]({"scenario_key": key, "reviewed": ["use_case"]}))["content"][0]["text"]
    assert "Kept as reviewed: use_case" in said
    assert "use_case" not in review_still_open(root, load_scenarios(root)).get(key, [])
    # Every other listed text closes the same way; then nothing is open.
    asyncio.run(tools["edit_scenario"]({"scenario_key": key, "reviewed": list(still)}))
    assert review_still_open(root, load_scenarios(root)) == {}


def test_editing_a_listed_text_closes_it_and_the_reply_lists_what_is_open(tmp_path, monkeypatch):
    from fi.alk.harness.amend import _open_review, review_still_open
    from fi.alk.harness.scenario import Scenario

    case = Scenario(
        name="refund_late", scenario_key="refund_late", use_case="Refund within the 30-day window", tests="the 30-day window"
    )
    _open_review(tmp_path, [case])
    assert review_still_open(tmp_path, [case]) == {"refund_late": ["tests", "use_case"]}
    edited = case.model_copy(update={"use_case": "Refund within the 14-day window"})
    assert review_still_open(tmp_path, [edited]) == {"refund_late": ["tests"]}

    client = BuilderClient()
    runtime = _runtime(tmp_path, client, monkeypatch)
    runtime._suite_here = lambda: [edited]  # type: ignore[method-assign]
    runtime._mint_published()
    runtime.conversation = EditingConversation(tmp_path, writes=False)
    _turn(runtime, {"content": "change the window to 14 days"})
    assert "Still to review against the rule that changed (neither edited nor kept since): refund_late: tests." in (
        _reply(client)
    )


def test_a_rule_source_quote_longer_than_a_line_is_refused_before_anything_changes(tmp_path):
    from fi.alk.harness.amend import add_rule

    root, contract = _cited_suite(tmp_path)
    before = list(contract.hard_constraints)
    done, said = add_rule(
        contract, root, rule="Never sell gift cards.", why="asked", source_file="knowledge/p.md", source_quote="x" * 501
    )
    assert not done and "at most 500 characters" in said and contract.hard_constraints == before


def test_a_contract_with_no_rule_sources_saves_as_before():
    from fi.alk.harness.contract import AgentContract

    assert "rule_sources" not in AgentContract(agent="shop").model_dump()


def test_a_rule_added_with_no_replaces_is_never_linked_to_one_that_reads_alike(tmp_path):
    from fi.alk.harness.amend import add_rule, begin_turn, drop_rule
    from fi.alk.harness.contract import rule_id

    root, contract = _cited_suite(tmp_path)
    old, new = "Refund only within 30 days of delivery.", "Refund only within 20 days of delivery."
    drop_rule(contract, root, rule=old, why="gone", orphan=True)
    # A later message: the drop is not this message's rewrite.
    begin_turn(root)
    done, said = add_rule(contract, root, rule=new, why="new")

    assert done and [one.replaced_by for one in contract.amendment_records] == ["", ""]
    assert [one.previous for one in contract.amendment_records] == ["", ""]
    assert "rest on what changed" not in said
    # The reply names the removal nothing replaces, so a rewrite made as remove and add can still be declared.
    assert f"{rule_id(old)}: {old}" in said and "replaces" in said

    done, said = add_rule(contract, root, rule=new, why="it rewords the 30-day rule", replaces=rule_id(old))

    assert done, said
    assert contract.hard_constraints.count(new) == 1
    removed, added = contract.amendment_records
    assert (removed.replaced_by, added.previous) == (rule_id(new), rule_id(old))
    assert "adds-a-big-mac" in said
    # Linked, it is no longer listed as a removal nothing replaces.
    done, said = add_rule(contract, root, rule="Never sell gift cards.", why="new")
    assert done and rule_id(old) not in said


def test_an_existing_rule_with_no_removal_to_link_is_still_refused(tmp_path):
    from fi.alk.harness.amend import add_rule

    root, contract = _cited_suite(tmp_path)
    done, said = add_rule(
        contract, root, rule="Never sell more than 130 items.", why="x", replaces="Refund only within 7 days."
    )
    assert not done and contract.amendment_records == []


def test_replacing_a_rule_that_is_not_there_changes_nothing(tmp_path):
    from fi.alk.harness.amend import add_rule

    root, contract = _cited_suite(tmp_path)
    before = (root / "contract.json").read_bytes()

    done, said = add_rule(contract, root, rule="Refund within 7 days.", why="x", replaces="Refund within 30 days")

    assert not done and "no rule" in said and "rule-" in said
    assert (root / "contract.json").read_bytes() == before
    assert contract.hard_constraints == ["Refund only within 30 days of delivery.", "Never sell more than 130 items."]


def test_correcting_a_tool_lists_the_cases_that_call_it(tmp_path):
    from fi.alk.harness.amend import fix_tool

    root, contract = _cited_suite(tmp_path)
    from fi.alk.harness.scenario_tools import load_scenarios

    tool = load_scenarios(root)[0].solution[-1].tool
    done, said = fix_tool(contract, root, tool_name=tool, why="read wrong", description="Adds one item to the cart.")

    assert done, said
    assert "adds-a-big-mac" in said and "adds-one-big-mac" in said
    assert contract.amendment_records[-1].model_dump() == {
        "kind": "tool", "key": tool, "action": "changed", "previous": "", "replaced_by": "", "text": ""
    }


def test_a_contract_with_no_amendment_records_saves_the_same_bytes(tmp_path):
    from fi.alk.harness.contract import write_contract

    root, contract = _cited_suite(tmp_path)
    write_contract(contract, root)
    assert "amendment_records" not in json.loads((root / "contract.json").read_text(encoding="utf-8"))


def test_dropping_a_case_names_the_key_that_restores_it(tmp_path):
    from test_nudge_turn import _suite

    from fi.alk.harness.scenario_tools import load_scenarios

    root = _suite(tmp_path, "adds-a-big-mac", "adds-one-big-mac")
    kept = load_scenarios(root)
    key = next(one.scenario_key for one in kept if one.name == "adds-a-big-mac")
    server = builder.suite_server(root, kept)
    drop = next(one for one in server.tools if one.name == "drop_scenarios")

    said = asyncio.run(drop.handler({"names": ["adds-a-big-mac"]}))["content"][0]["text"]
    assert f"adds-a-big-mac (scenario_key {key})" in said
    assert 'restored_from {"key": its scenario_key}: it takes that key back' in said


def test_finding_removed_cases_asks_the_platform_for_them(tmp_path, monkeypatch):
    class RemovedClient(BuilderClient):
        async def scenarios(self, query):
            self.queries.append(query)
            return {"rows": [{"scenario_key": "refund-late", "name": "refund_late", "suite_version": "v-3",
                              "content": {"name": "refund_late", "instruction": "Ask for a refund."}}]}

    client = RemovedClient()
    runtime = _runtime(tmp_path, client, monkeypatch)
    spec = next(spec for spec in runtime._builder_platform_server().tools if spec.name == "find_scenarios")

    asyncio.run(spec.handler({"removed": True, "search": "refund"}))

    assert client.queries == [{"removed": True, "search": "refund"}]
    # The builder is told it can ask, and what a removed case comes back with.
    assert "removed" in str(spec.input_schema)
    assert "suite_version it last existed in" in spec.description
    # Kept, so restoring it can say what changed.
    from fi.alk.harness.scenario_tools import REMOVED_CASES

    kept = json.loads((tmp_path / REMOVED_CASES).read_text(encoding="utf-8"))
    assert kept == {"refund-late": {"name": "refund_late", "instruction": "Ask for a refund."}}


def _drop_30():
    return {"rule": "Refund only within 30 days.", "why": "policy changed"}


def _add_20():
    return {"rule": "Refund only within 20 days.", "why": "policy changed", "replaces": "Refund only within 30 days."}


def test_a_plan_is_confirmed_once_and_its_exact_calls_then_run_without_asking(tmp_path, monkeypatch):
    questions = []
    runtime, guarded, ran, offered = _guarded_refund_changes(tmp_path, monkeypatch, lambda asked: "No")

    async def ask(tool, payload, context):
        questions.append(payload)
        return {"content": [{"type": "text", "text": payload["options"][0]}]}

    runtime._ask = ask
    runtime._turn_message_id = "m1"
    plan = [{"tool": "drop_rule", "arguments": _drop_30()}, {"tool": "add_rule", "arguments": _add_20()}]
    said = asyncio.run(runtime._confirm_plan(plan))
    assert not said.get("is_error"), said
    # One question; each change shown as the call it is, from its own arguments, never the model's summary.
    [question] = questions
    assert question["question"].startswith("Apply these 2 changes?")
    assert "1. drop_rule (rule: Refund only within 30 days.; why: policy changed)" in question["question"]
    assert question["options"] == ["Yes, apply these 2 changes", "No"] and question["options_only"] is True

    # The listed calls run unasked, arguments in any order.
    asyncio.run(guarded("drop_rule")(dict(reversed(list(_drop_30().items())))))
    asyncio.run(guarded("add_rule")(_add_20()))
    assert len(ran) == 2 and len(questions) == 1
    # A listed call runs once: the same call again is asked about.
    asyncio.run(guarded("drop_rule")(_drop_30()))
    assert len(questions) == 2


def test_a_plan_says_outright_which_calls_add_a_new_scenario(tmp_path, monkeypatch):
    questions = []
    runtime, guarded, ran, offered = _guarded_refund_changes(tmp_path, monkeypatch, lambda asked: "No")

    async def ask(tool, payload, context):
        questions.append(payload)
        return {"content": [{"type": "text", "text": "No"}]}

    runtime._ask = ask
    runtime._turn_message_id = "m1"
    from types import SimpleNamespace

    runtime.conversation.stage = SimpleNamespace(
        kept=[SimpleNamespace(scenario_key="late-refund", name="late_refund"), SimpleNamespace(scenario_key="k2", name="by_name")]
    )
    edit = {"tool": "submit_scenario", "arguments": {"name": "late_refund", "scenario_key": "late-refund"}}
    by_name = {"tool": "submit_scenario", "arguments": {"name": "by_name"}}
    add = {"tool": "submit_scenario", "arguments": {"name": "late_refund_21_days"}}
    asyncio.run(runtime._confirm_plan([{"tool": "add_rule", "arguments": _add_20()}, edit, by_name, add]))

    [question] = questions
    assert question["question"].startswith("Apply these 4 changes? 1 of them adds a new scenario.")
    assert "\n4. NEW SCENARIO: submit_scenario (name: late_refund_21_days)" in question["question"]
    # A submission matching a kept case by key, or by name with no key, changes that case.
    assert "\n2. submit_scenario" in question["question"] and "\n3. submit_scenario (name: by_name)" in question["question"]


def test_a_plan_shows_a_long_argument_cut_short_and_still_approves_the_whole_call():
    from fi.alk.harness.hosted_chat_entrypoint import _SHOWN_PER_ARGUMENT, _call_line

    payload = {"scenarios": [{"name": f"case-{n}", "instruction": "x" * 80} for n in range(40)]}
    line = _call_line("save_changes", {"changes": payload, "why": "tidy"})

    assert len(line) < 3 * _SHOWN_PER_ARGUMENT and "more characters)" in line and "why: tidy" in line


def test_a_listed_tool_called_with_other_arguments_is_asked_about(tmp_path, monkeypatch):
    """A plan approves drop_rule on rule A, never drop_rule on rule B."""
    asked = []
    runtime, guarded, ran, offered = _guarded_refund_changes(tmp_path, monkeypatch, lambda n: "No")

    async def yes_to_plan(tool, payload, context):
        asked.append(tool)
        return {"content": [{"type": "text", "text": payload["options"][0] if tool == "confirm_plan" else "No"}]}

    runtime._ask = yes_to_plan
    runtime._turn_message_id = "m1"
    asyncio.run(runtime._confirm_plan([{"tool": "drop_rule", "arguments": _drop_30()}]))

    asyncio.run(guarded("drop_rule")({"rule": "Never sell more than 130 items.", "why": "policy changed"}))

    assert asked == ["confirm_plan", "drop_rule"] and ran == []


def test_a_plan_without_exact_arguments_is_not_offered(tmp_path, monkeypatch):
    runtime, guarded, ran, offered = _guarded_refund_changes(tmp_path, monkeypatch, lambda n: "Yes, apply this change")
    runtime._turn_message_id = "m1"

    said = asyncio.run(runtime._confirm_plan([{"tool": "drop_rule", "what": "Remove the 30-day rule"}]))

    assert said["is_error"] and "exact arguments" in said["content"][0]["text"] and offered == []


def test_a_plan_the_person_turns_down_makes_no_change(tmp_path, monkeypatch):
    runtime, guarded, ran, offered = _guarded_refund_changes(tmp_path, monkeypatch, lambda asked: "No")
    runtime._turn_message_id = "m1"

    said = asyncio.run(runtime._confirm_plan([{"tool": "drop_rule", "arguments": _drop_30()}]))

    assert said["is_error"] and "did not approve" in said["content"][0]["text"]
    asyncio.run(guarded("drop_rule")(_drop_30()))
    assert ran == [] and len(offered) == 2


def test_a_plan_approved_for_one_message_is_not_used_for_the_next(tmp_path, monkeypatch):
    runtime, guarded, ran, offered = _guarded_refund_changes(tmp_path, monkeypatch, lambda asked: "No")

    async def yes(tool, payload, context):
        return {"content": [{"type": "text", "text": payload["options"][0]}]}

    runtime._ask = yes
    runtime._turn_message_id = "m1"
    asyncio.run(runtime._confirm_plan([{"tool": "drop_rule", "arguments": _drop_30()}]))
    asked = []

    async def no(tool, payload, context):
        asked.append(payload)
        return {"content": [{"type": "text", "text": "No"}]}

    runtime._ask = no
    runtime._turn_message_id = "m2"
    asyncio.run(guarded("drop_rule")(_drop_30()))
    assert ran == [] and len(asked) == 1


@pytest.mark.parametrize(
    "schema",
    [None, "futureagi.environment-bundle.v1", "futureagi.environment-bundle.v2"],
)
def test_after_saved_never_runs_legacy_v1_session_export(tmp_path, monkeypatch, schema):
    """Hosted builds seal their environment bundle during runtime validation (V2), never via the
    legacy v1 session export in _after_saved()."""
    runtime = _runtime(tmp_path, BuilderClient(), monkeypatch)
    bundle = tmp_path / "environment-bundle"
    expected_manifest = None
    if schema is not None:
        bundle.mkdir()
        expected_manifest = json.dumps({"schema_version": schema})
        (bundle / "manifest.json").write_text(expected_manifest, encoding="utf-8")
    (tmp_path / "generic-harness").mkdir()
    (tmp_path / "generic-harness" / "source-model.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(runtime, "_what_exists", lambda: (True, True))
    calls = []
    monkeypatch.setattr("fi.alk.harness.cli.after_world", lambda *args: calls.append(args))

    runtime._after_saved()

    assert calls == []
    if expected_manifest is None:
        assert not bundle.exists()
    else:
        assert (bundle / "manifest.json").read_text(encoding="utf-8") == expected_manifest


def test_carry_on_survives_after_saved_error(tmp_path, monkeypatch):
    """An unexpected error from _after_saved (e.g. during source-model discovery) must not crash
    _carry_on() into an infinite restart loop; the carry-on continue turn still runs."""
    from fi.alk.harness.bundle import BundleError

    client = BuilderClient()
    client.turn_context = {**client.capabilities.turn_context, "capabilities": {"control_only": True}}
    runtime = _runtime(tmp_path, client, monkeypatch)
    monkeypatch.setattr(runtime, "_what_exists", lambda: (True, True))

    def boom():
        raise BundleError("bundle_source_symlink_forbidden: .claude/skills")

    monkeypatch.setattr(runtime, "_after_saved", boom)
    handled = []

    async def fake_handle(cmd):
        handled.append(cmd)

    monkeypatch.setattr(runtime, "_handle", fake_handle)

    assert asyncio.run(runtime._carry_on()) is True
    assert len(handled) == 1
    assert handled[0]["kind"] == "continue"
    assert "not finished" in handled[0]["payload"]["content"]


def _run_with_heartbeat(coro_factory):
    """Run an async tool call alongside a periodic heartbeat task and return (result, tick_count)."""

    async def runner():
        ticks = 0
        done = asyncio.Event()

        async def heartbeat():
            nonlocal ticks
            while not done.is_set():
                await asyncio.sleep(0.02)
                ticks += 1

        task = asyncio.create_task(heartbeat())
        try:
            result = await coro_factory()
        finally:
            done.set()
            await task
        return result, ticks

    return asyncio.run(runner())


def test_finish_build_does_not_block_event_loop(tmp_path, monkeypatch):
    import threading
    import time
    from types import SimpleNamespace

    from fi.alk.harness import scenario_tools
    from fi.alk.harness.proofs import Proof, record_proof

    class LiveBuildClient(BuilderClient):
        def __init__(self):
            super().__init__()
            self.turn_context = {**self.capabilities.turn_context, "capabilities": {"control_only": True}}

        async def overview(self):
            return {}

    monkeypatch.setenv("ALK_HARNESS", "claude")
    policy = tmp_path / "policy.yaml"
    policy.write_text(
        "schema_version: 1\nharness_chat:\n  enabled: true\n  stages:\n    builder:\n      enabled: true\n",
        encoding="utf-8",
    )
    workspace = tmp_path / "authoring"
    workspace.mkdir()
    runtime = HostedChatRuntime(
        client=LiveBuildClient(),  # type: ignore[arg-type]
        policy=load_chat_policy(policy),
        workspace=workspace,
        source=tmp_path,
        job={"metadata": {"agent_name": "demo"}, "scenario_count": 1},
    )
    stage = asyncio.run(runtime._open_builder())
    finish = next(one for one in stage.spec.servers["platform"].tools if one.name == "finish_build")
    kept = [SimpleNamespace(name="case-0", scenario_key="case-0")]
    record_proof(
        workspace,
        "case-0",
        Proof(ready=True, solvable=True, vacuous=False, assumed=[], controls=[]),
        solution_steps=1,
    )
    monkeypatch.setattr(runtime, "_what_exists", lambda: (True, True))
    monkeypatch.setattr(runtime, "_after_saved", lambda **kwargs: None)
    monkeypatch.setattr(scenario_tools, "load_scenarios", lambda path: kept)

    main_tid = threading.get_ident()
    seen_tids: list[int] = []

    def slow_suite_health(*args, **kwargs):
        seen_tids.append(threading.get_ident())
        time.sleep(0.15)
        return []

    monkeypatch.setattr(builder, "suite_health", slow_suite_health)

    said, ticks = _run_with_heartbeat(lambda: finish.handler({}))
    assert not said.get("is_error")
    assert seen_tids and seen_tids[0] != main_tid
    assert ticks >= 3


def test_check_health_does_not_block_event_loop(tmp_path, monkeypatch):
    import threading
    import time
    from test_nudge_turn import _suite

    from fi.alk.harness.scenario_tools import load_scenarios

    root = _suite(tmp_path, "adds-a-big-mac")
    server = builder.suite_server(root, load_scenarios(root))
    check = next(one for one in server.tools if one.name == "check_health")

    main_tid = threading.get_ident()
    seen_tids: list[int] = []

    def slow_suite_health(*args, **kwargs):
        seen_tids.append(threading.get_ident())
        time.sleep(0.15)
        return []

    monkeypatch.setattr(builder, "suite_health", slow_suite_health)

    said, ticks = _run_with_heartbeat(lambda: check.handler({"prove": True}))
    assert "Healthy" in said["content"][0]["text"]
    assert seen_tids and seen_tids[0] != main_tid
    assert ticks >= 3


def test_prove_scenarios_does_not_block_event_loop(tmp_path, monkeypatch):
    import threading
    import time
    from test_nudge_turn import _suite

    from fi.alk.harness import prove as prove_mod
    from fi.alk.harness.proofs import Proof
    from fi.alk.harness.scenario_tools import load_scenarios

    root = _suite(tmp_path, "adds-a-big-mac")

    main_tid = threading.get_ident()
    seen_tids: list[int] = []

    def slow_prove(*args, **kwargs):
        seen_tids.append(threading.get_ident())
        time.sleep(0.15)
        return Proof(ready=True, solvable=True, vacuous=False, assumed=[], controls=[])

    monkeypatch.setattr(prove_mod, "prove", slow_prove)
    server = builder.suite_server(root, load_scenarios(root))
    prove_tool = next(one for one in server.tools if one.name == "prove_scenarios")

    said, ticks = _run_with_heartbeat(lambda: prove_tool.handler({"names": ["adds-a-big-mac"]}))
    assert "adds-a-big-mac: holds" in said["content"][0]["text"]
    assert seen_tids and seen_tids[0] != main_tid
    assert ticks >= 3


def test_submit_scenario_does_not_block_event_loop(tmp_path, monkeypatch):
    import threading
    import time
    from test_nudge_turn import _suite

    from fi.alk.harness import scenario_tools

    root = _suite(tmp_path, "adds-a-big-mac")
    contract = builder.contract_of(root)
    assert contract is not None
    server, _kept = scenario_tools.scenario_tools(contract, root, root, wanted=5)
    submit = next(one for one in server.tools if one.name == "submit_scenario")

    main_tid = threading.get_ident()
    seen_tids: list[int] = []

    def slow_accept(*args, **kwargs):
        seen_tids.append(threading.get_ident())
        time.sleep(0.15)
        return {"content": [{"type": "text", "text": "Kept."}]}

    monkeypatch.setattr(scenario_tools, "accept_scenario", slow_accept)

    payload = {
        "name": "case-0",
        "kind": "happy_path",
        "persona": {"name": "Sam Patel", "goal": "Add a Big Mac", "tone": "calm"},
        "opening": "Hi, can I get a Big Mac?",
        "setup": [],
        "ready_check": "return True",
        "solution": [],
        "check": "return True",
        "sub_goals": [],
        "negative_controls": [],
    }
    said, ticks = _run_with_heartbeat(lambda: submit.handler(payload))
    assert "Kept." in said["content"][0]["text"]
    assert seen_tids and seen_tids[0] != main_tid
    assert ticks >= 3


def _live_build_runtime(tmp_path, monkeypatch, *, client_cls=None, scenario_count=3):
    from test_nudge_turn import _suite

    from fi.alk.harness.proofs import Proof, record_proof

    class LiveBuildClient(BuilderClient):
        def __init__(self):
            super().__init__()
            self.turn_context = {**self.capabilities.turn_context, "capabilities": {"control_only": True}}

        async def overview(self):
            return {}

    monkeypatch.setenv("ALK_HARNESS", "claude")
    policy = tmp_path / "policy.yaml"
    policy.write_text(
        "schema_version: 1\nharness_chat:\n  enabled: true\n  stages:\n    builder:\n      enabled: true\n",
        encoding="utf-8",
    )
    names = [f"case-{idx}" for idx in range(scenario_count)]
    workspace = _suite(tmp_path / "authoring", *names)
    for name in names:
        record_proof(
            workspace,
            name,
            Proof(ready=True, solvable=True, vacuous=False, assumed=[], controls=[]),
            solution_steps=1,
        )
    client = (client_cls or LiveBuildClient)()
    runtime = HostedChatRuntime(
        client=client,  # type: ignore[arg-type]
        policy=load_chat_policy(policy),
        workspace=workspace,
        source=tmp_path,
        job={"metadata": {"agent_name": "demo"}, "scenario_count": scenario_count},
    )
    monkeypatch.setattr(runtime, "_what_exists", lambda: (True, True))
    monkeypatch.setattr(runtime, "_after_saved", lambda **kwargs: None)
    return runtime, client


def test_finish_build_emits_per_scenario_progress_events(tmp_path, monkeypatch):
    import threading
    import time

    from fi.alk.harness import prove as prove_mod
    from fi.alk.harness.proofs import Proof

    runtime, client = _live_build_runtime(tmp_path, monkeypatch, scenario_count=3)
    stage = asyncio.run(runtime._open_builder())
    assert stage.tool_progress_at is not None
    assert stage.tool_progress_at() == 0.0
    finish = next(one for one in stage.spec.servers["platform"].tools if one.name == "finish_build")

    main_tid = threading.get_ident()
    seen_tids: list[int] = []
    emitted_during_prove: list[int] = []

    def slow_prove(*args, **kwargs):
        seen_tids.append(threading.get_ident())
        time.sleep(0.05)
        emitted_during_prove.append(
            sum(1 for ev in client.events if ev.get("kind") == "authoring_activity")
        )
        return Proof(ready=True, solvable=True, vacuous=False, assumed=[], controls=[])

    monkeypatch.setattr(prove_mod, "prove", slow_prove)

    said, ticks = _run_with_heartbeat(lambda: finish.handler({}))
    assert not said.get("is_error")
    assert seen_tids and all(tid != main_tid for tid in seen_tids)
    assert ticks >= 3
    assert stage.tool_progress_at() > 0.0
    assert emitted_during_prove[0] >= 1

    progress_events = [
        ev["payload"]["event"]
        for ev in client.events
        if ev.get("kind") == "authoring_activity"
        and (ev.get("payload") or {}).get("event_type") == "finish_build_progress"
    ]
    expected = ["proving 1 of 3", "proving 2 of 3", "proving 3 of 3"]
    assert [ev["text"] for ev in progress_events] == expected
    assert [ev["message"] for ev in progress_events] == expected


def test_finish_build_ignores_progress_emit_failures(tmp_path, monkeypatch):
    from fi.alk.harness import prove as prove_mod
    from fi.alk.harness.proofs import Proof

    class FailingEmitClient(BuilderClient):
        def __init__(self):
            super().__init__()
            self.emit_attempts = 0
            self.turn_context = {**self.capabilities.turn_context, "capabilities": {"control_only": True}}

        async def overview(self):
            return {}

        async def emit(self, kind, **kwargs):
            if kind == "authoring_activity":
                self.emit_attempts += 1
                raise RuntimeError("transient emit failure")
            return await super().emit(kind, **kwargs)

    runtime, _client = _live_build_runtime(
        tmp_path, monkeypatch, client_cls=FailingEmitClient, scenario_count=2
    )
    stage = asyncio.run(runtime._open_builder())
    finish = next(one for one in stage.spec.servers["platform"].tools if one.name == "finish_build")

    monkeypatch.setattr(
        prove_mod,
        "prove",
        lambda *args, **kwargs: Proof(ready=True, solvable=True, vacuous=False, assumed=[], controls=[]),
    )

    said = asyncio.run(finish.handler({}))
    assert not said.get("is_error")
    assert _client.emit_attempts >= 1


def test_suite_health_ignores_failing_progress_callback(tmp_path, monkeypatch):
    from test_nudge_turn import _suite

    from fi.alk.harness import prove as prove_mod
    from fi.alk.harness.proofs import Proof
    from fi.alk.harness.scenario_tools import load_scenarios

    workspace = _suite(tmp_path, "case-0")
    contract = builder.contract_of(workspace)
    kept = load_scenarios(workspace)
    monkeypatch.setattr(
        prove_mod,
        "prove",
        lambda *args, **kwargs: Proof(ready=True, solvable=True, vacuous=False, assumed=[], controls=[]),
    )

    def broken_progress(_message: str) -> None:
        raise ValueError("callback exploded")

    problems = builder.suite_health(
        contract,
        workspace,
        kept,
        prove_all=True,
        sealed=False,
        on_progress=broken_progress,
    )
    assert problems == []


def test_check_health_prove_emits_progress_events_and_updates_tool_progress_at(tmp_path, monkeypatch):
    import time

    from fi.alk.harness import prove as prove_mod
    from fi.alk.harness.proofs import Proof

    runtime, client = _live_build_runtime(tmp_path, monkeypatch, scenario_count=3)
    stage = asyncio.run(runtime._open_builder())
    assert stage.tool_progress_at is not None
    assert stage.tool_progress_at() == 0.0
    check = next(one for one in stage.spec.servers["suite"].tools if one.name == "check_health")

    emitted_during_prove: list[int] = []

    def slow_prove(*args, **kwargs):
        time.sleep(0.05)
        emitted_during_prove.append(
            sum(1 for ev in client.events if ev.get("kind") == "authoring_activity")
        )
        return Proof(ready=True, solvable=True, vacuous=False, assumed=[], controls=[])

    monkeypatch.setattr(prove_mod, "prove", slow_prove)

    said, ticks = _run_with_heartbeat(lambda: check.handler({"prove": True}))
    assert "Healthy" in said["content"][0]["text"]
    assert ticks >= 3
    assert stage.tool_progress_at() > 0.0
    assert emitted_during_prove[0] >= 1

    progress_events = [
        ev["payload"]["event"]
        for ev in client.events
        if ev.get("kind") == "authoring_activity"
        and (ev.get("payload") or {}).get("event_type") == "tool_progress"
    ]
    expected = ["proving 1 of 3", "proving 2 of 3", "proving 3 of 3"]
    assert [ev["text"] for ev in progress_events] == expected
    assert [ev["message"] for ev in progress_events] == expected


def test_suite_health_prove_uses_context_progress_reporter_without_explicit_arg(tmp_path, monkeypatch):
    from test_nudge_turn import _suite

    from fi.alk.harness import prove as prove_mod
    from fi.alk.harness.progress import progress_scope
    from fi.alk.harness.proofs import Proof
    from fi.alk.harness.scenario_tools import load_scenarios

    workspace = _suite(tmp_path, "case-0", "case-1")
    contract = builder.contract_of(workspace)
    kept = load_scenarios(workspace)
    monkeypatch.setattr(
        prove_mod,
        "prove",
        lambda *args, **kwargs: Proof(ready=True, solvable=True, vacuous=False, assumed=[], controls=[]),
    )

    seen: list[str] = []
    with progress_scope(seen.append):
        problems = builder.suite_health(contract, workspace, kept, prove_all=True, sealed=False)

    assert problems == []
    assert seen == ["proving 1 of 2", "proving 2 of 2"]


def test_prove_scenarios_emits_progress_events_and_updates_tool_progress_at(tmp_path, monkeypatch):
    import time

    from fi.alk.harness import prove as prove_mod
    from fi.alk.harness.proofs import Proof

    runtime, client = _live_build_runtime(tmp_path, monkeypatch, scenario_count=2)

    def slow_prove(*args, **kwargs):
        time.sleep(0.08)
        return Proof(ready=True, solvable=True, vacuous=False, assumed=[], controls=[])

    monkeypatch.setattr(prove_mod, "prove", slow_prove)
    stage = asyncio.run(runtime._open_builder())
    assert stage.tool_progress_at is not None
    prove_tool = next(one for one in stage.spec.servers["suite"].tools if one.name == "prove_scenarios")

    said, ticks = _run_with_heartbeat(lambda: prove_tool.handler({"names": ["case-0", "case-1"]}))
    assert "case-0: holds" in said["content"][0]["text"]
    assert "case-1: holds" in said["content"][0]["text"]
    assert ticks >= 2
    assert stage.tool_progress_at() > 0.0

    progress_events = [
        ev["payload"]["event"]
        for ev in client.events
        if ev.get("kind") == "authoring_activity"
        and (ev.get("payload") or {}).get("event_type") == "tool_progress"
    ]
    expected = ["proving 1 of 2", "proving 2 of 2"]
    assert [ev["text"] for ev in progress_events] == expected
    assert [ev["message"] for ev in progress_events] == expected


def test_add_sub_goal_reproves_with_progress_and_does_not_block_event_loop(tmp_path, monkeypatch):
    import threading
    import time

    from fi.alk.harness import scenario_tools
    from fi.alk.harness.proofs import Proof

    runtime, client = _live_build_runtime(tmp_path, monkeypatch, scenario_count=2)
    stage = asyncio.run(runtime._open_builder())
    assert stage.tool_progress_at is not None
    add_sub_goal = next(one for one in stage.spec.servers["scenarios"].tools if one.name == "add_sub_goal")

    main_tid = threading.get_ident()
    seen_tids: list[int] = []

    def slow_prove(*args, **kwargs):
        seen_tids.append(threading.get_ident())
        time.sleep(0.08)
        return Proof(ready=True, solvable=True, vacuous=False, assumed=[], controls=[])

    monkeypatch.setattr(scenario_tools, "prove", slow_prove)

    said, ticks = _run_with_heartbeat(
        lambda: add_sub_goal.handler(
            {
                "name": "item-added",
                "what": "the item reached the cart",
                "check": (
                    "def check(world, calls):\n"
                    "    rows = world.state()['cart']\n"
                    "    return None if len(rows) >= 1 else 'empty cart'\n"
                ),
            }
        )
    )
    assert not said.get("is_error")
    assert seen_tids and all(tid != main_tid for tid in seen_tids)
    assert ticks >= 2
    assert stage.tool_progress_at() > 0.0

    progress_events = [
        ev["payload"]["event"]
        for ev in client.events
        if ev.get("kind") == "authoring_activity"
        and (ev.get("payload") or {}).get("event_type") == "tool_progress"
    ]
    expected = ["re-proving 1 of 2", "re-proving 2 of 2"]
    assert [ev["text"] for ev in progress_events] == expected
    assert [ev["message"] for ev in progress_events] == expected


def test_report_update_emits_progress_and_does_not_block_event_loop(tmp_path, monkeypatch):
    import threading
    import time

    from fi.alk.harness import nudge
    from fi.alk.harness.proofs import Proof

    runtime, client = _live_build_runtime(tmp_path, monkeypatch, scenario_count=2)
    runtime._nudge = {
        "stage": nudge.SUITE,
        "summary": "Check suite after agent update",
        "from_version": "1",
        "to_version": "2",
    }
    stage = asyncio.run(runtime._open_builder())
    assert stage.tool_progress_at is not None
    report = next(one for one in stage.spec.servers[nudge.NUDGE_SERVER].tools if one.name == "report_update")

    main_tid = threading.get_ident()
    seen_tids: list[int] = []

    def slow_prove(*args, **kwargs):
        seen_tids.append(threading.get_ident())
        time.sleep(0.05)
        return Proof(ready=True, solvable=True, vacuous=False, assumed=[], controls=[])

    monkeypatch.setattr(nudge, "prove", slow_prove)

    said, ticks = _run_with_heartbeat(
        lambda: report.handler({"changed": False, "notes": "Checked all scenarios"})
    )
    assert not said.get("is_error")
    assert seen_tids and all(tid != main_tid for tid in seen_tids)
    assert ticks >= 2
    assert stage.tool_progress_at() > 0.0

    progress_events = [
        ev["payload"]["event"]
        for ev in client.events
        if ev.get("kind") == "authoring_activity"
        and (ev.get("payload") or {}).get("event_type") == "tool_progress"
    ]
    expected = ["checking 1 of 2", "checking 2 of 2"]
    assert [ev["text"] for ev in progress_events] == expected
    assert [ev["message"] for ev in progress_events] == expected


def test_submit_scenario_emits_keepalive_progress_for_slow_single_call(tmp_path, monkeypatch):
    import time

    from fi.alk.harness import progress, scenario_tools

    runtime, client = _live_build_runtime(tmp_path, monkeypatch, scenario_count=1)
    stage = asyncio.run(runtime._open_builder())
    assert stage.tool_progress_at is not None
    submit = next(one for one in stage.spec.servers["scenarios"].tools if one.name == "submit_scenario")

    orig_run_blocking = progress.run_blocking_with_progress

    async def fast_keepalive(*args, **kwargs):
        kwargs["keepalive_interval"] = 0.02
        return await orig_run_blocking(*args, **kwargs)

    monkeypatch.setattr(scenario_tools, "run_blocking_with_progress", fast_keepalive)

    def slow_accept(*args, **kwargs):
        time.sleep(0.08)
        return {"content": [{"type": "text", "text": "Kept."}]}

    monkeypatch.setattr(scenario_tools, "accept_scenario", slow_accept)

    payload = {
        "name": "case-0",
        "kind": "happy_path",
        "persona": {"name": "Sam Patel", "goal": "Add a Big Mac", "tone": "calm"},
        "opening": "Hi, can I get a Big Mac?",
        "setup": [],
        "ready_check": "return True",
        "solution": [],
        "check": "return True",
        "sub_goals": [],
        "negative_controls": [],
    }
    said, ticks = _run_with_heartbeat(lambda: submit.handler(payload))
    assert "Kept." in said["content"][0]["text"]
    assert ticks >= 2
    assert stage.tool_progress_at() > 0.0

    keepalive_events = [
        ev["payload"]["event"]
        for ev in client.events
        if ev.get("kind") == "authoring_activity"
        and (ev.get("payload") or {}).get("event_type") == "tool_progress"
    ]
    assert keepalive_events
    assert all(ev["text"] == "proving scenario" and ev["message"] == "proving scenario" for ev in keepalive_events)


def test_run_blocking_with_progress_stops_keepalives_and_raises_on_budget():
    import threading

    from fi.alk.harness.progress import run_blocking_with_progress

    release = threading.Event()
    reports: list[str] = []

    def never_returns():
        release.wait(timeout=5.0)
        return "done"

    async def exercise():
        with pytest.raises(TimeoutError, match="proving scenario exceeded its 0.1s budget"):
            await run_blocking_with_progress(
                never_returns,
                max_duration_seconds=0.1,
                on_progress=reports.append,
                keepalive_message="proving scenario",
                keepalive_interval=0.03,
            )
        count_at_timeout = len(reports)
        await asyncio.sleep(0.08)
        assert len(reports) == count_at_timeout

    try:
        asyncio.run(exercise())
        assert 1 <= len(reports) <= 4
    finally:
        release.set()


def test_async_progress_bridge_requires_running_loop_unless_explicit():
    from fi.alk.harness.progress import AsyncProgressBridge

    async def emit(_message: str) -> None:
        return None

    with pytest.raises(
        RuntimeError,
        match="AsyncProgressBridge requires a running event loop or an explicit loop argument",
    ):
        AsyncProgressBridge(emit)

    loop = asyncio.new_event_loop()
    try:
        bridge = AsyncProgressBridge(emit, loop=loop)
        assert bridge._loop is loop
    finally:
        loop.close()


def test_journal_scenario_concurrent_writers_do_not_interleave(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    from fi.alk.harness.scenario import Scenario
    from fi.alk.harness.scenario_tools import JOURNAL, journal_scenario, journalled

    def _make_scenario(idx: int) -> Scenario:
        return Scenario.model_validate(
            {
                "name": f"case-{idx}",
                "kind": "happy_path",
                "persona": {"name": f"User {idx}", "personality": "calm"},
                "instruction": f"Hello from scenario {idx} " + ("x" * 16000),
                "setup_code": "",
                "ready_code": "return True",
                "solution": [],
                "tests": "",
                "sub_goals": [],
                "negative_controls": [],
            }
        )

    total = 40

    def _write_one(idx: int) -> None:
        old = _make_scenario(idx + 1000) if idx % 5 == 0 else None
        journal_scenario(_make_scenario(idx), tmp_path, replaces=old)

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(_write_one, range(total)))

    raw_lines = (tmp_path / JOURNAL).read_text(encoding="utf-8").splitlines()
    expected_lines = total + sum(1 for idx in range(total) if idx % 5 == 0)
    assert len(raw_lines) == expected_lines

    parsed = [json.loads(line) for line in raw_lines]
    dropped_by_name: dict[str, dict] = {}
    scenarios_by_name: dict[str, dict] = {}
    for pos, entry in enumerate(parsed):
        if "dropped" in entry:
            dropped_by_name[entry["dropped"]] = entry
            # A rename writes its dropped line and replacement scenario in one locked write.
            assert pos + 1 < len(parsed)
            assert "name" in parsed[pos + 1]
        else:
            scenarios_by_name[entry["name"]] = entry

    assert set(dropped_by_name) == {f"case-{idx + 1000}" for idx in range(0, total, 5)}
    for idx in range(0, total, 5):
        was = dropped_by_name[f"case-{idx + 1000}"]["was"]
        assert was["name"] == f"case-{idx + 1000}"
        assert was["instruction"] == f"Hello from scenario {idx + 1000} " + ("x" * 16000)

    assert set(scenarios_by_name) == {f"case-{idx}" for idx in range(total)}
    for idx in range(total):
        entry = scenarios_by_name[f"case-{idx}"]
        assert entry["instruction"] == f"Hello from scenario {idx} " + ("x" * 16000)
        assert Scenario.model_validate(entry).name == f"case-{idx}"

    recovered = {one.name for one in journalled(tmp_path)}
    assert recovered == {f"case-{idx}" for idx in range(total)}



def test_run_blocking_with_progress_silences_abandoned_worker_progress():
    import threading
    import time

    from fi.alk.harness.progress import report_progress, run_blocking_with_progress

    entered = threading.Event()
    timed_out = threading.Event()
    release = threading.Event()
    leaked_done = threading.Event()
    reports: list[str] = []

    def worker():
        report_progress("before-timeout")
        entered.set()
        timed_out.wait(timeout=5.0)
        report_progress("after-timeout-1")
        time.sleep(0.02)
        report_progress("after-timeout-2")
        leaked_done.set()
        release.wait(timeout=5.0)
        return "done"

    async def exercise():
        with pytest.raises(TimeoutError):
            await run_blocking_with_progress(
                worker,
                max_duration_seconds=0.05,
                on_progress=reports.append,
                keepalive_interval=0.0,
            )
        timed_out.set()
        assert await asyncio.to_thread(leaked_done.wait, 2.0)

    try:
        asyncio.run(exercise())
        assert "before-timeout" in reports
        assert not any(msg.startswith("after-timeout") for msg in reports)
    finally:
        timed_out.set()
        release.set()


def test_post_turn_seal_timeout_writes_failure_file_and_chat_message(tmp_path, monkeypatch):
    from fi.alk.harness import hosted_chat_entrypoint
    from fi.alk.harness.failure_file import FAILURE_FILE

    runtime, client = _live_build_runtime(tmp_path, monkeypatch, scenario_count=1)
    monkeypatch.setattr(runtime, "_what_exists", lambda: (True, False))
    monkeypatch.setattr(runtime, "_environment_refused", lambda: False)

    async def fake_run_blocking(*args, **kwargs):
        raise TimeoutError("sealing environment exceeded its 600.0s budget")

    monkeypatch.setattr(hosted_chat_entrypoint, "run_blocking_with_progress", fake_run_blocking)

    continued = asyncio.run(runtime._carry_on())
    assert continued is False
    failure_path = runtime.workspace / FAILURE_FILE
    assert failure_path.is_file()
    failure = json.loads(failure_path.read_text(encoding="utf-8"))
    assert failure["code"] == "environment_seal_timeout"
    chat_errors = [
        ev for ev in client.events
        if ev.get("kind") == "assistant_message"
        and (ev.get("payload") or {}).get("error") == "environment_seal_timeout"
    ]
    assert len(chat_errors) == 1
    assert "timed out" in chat_errors[0]["payload"]["text"].lower()


def test_tool_timeouts_return_plain_error_instead_of_raising(tmp_path, monkeypatch):
    from fi.alk.harness import hosted_chat_entrypoint, nudge, scenario_tools

    async def always_timeout(*args, **kwargs):
        raise TimeoutError("step exceeded its 10.0s budget")

    runtime, _client = _live_build_runtime(tmp_path, monkeypatch, scenario_count=2)
    stage = asyncio.run(runtime._open_builder())

    finish = next(one for one in stage.spec.servers["platform"].tools if one.name == "finish_build")
    check_health = next(one for one in stage.spec.servers["suite"].tools if one.name == "check_health")
    prove_scenarios = next(one for one in stage.spec.servers["suite"].tools if one.name == "prove_scenarios")
    add_sg = next(one for one in stage.spec.servers["scenarios"].tools if one.name == "add_sub_goal")
    submit = next(one for one in stage.spec.servers["scenarios"].tools if one.name == "submit_scenario")
    edit = next(one for one in stage.spec.servers["scenarios"].tools if one.name == "edit_scenario")

    runtime._nudge = {
        "stage": nudge.SUITE,
        "summary": "Check suite after agent update",
        "from_version": "1",
        "to_version": "2",
    }
    nudge_stage = asyncio.run(runtime._open_builder())
    report = next(one for one in nudge_stage.spec.servers[nudge.NUDGE_SERVER].tools if one.name == "report_update")

    monkeypatch.setattr(hosted_chat_entrypoint, "run_blocking_with_progress", always_timeout)
    monkeypatch.setattr(builder, "run_blocking_with_progress", always_timeout)
    monkeypatch.setattr(scenario_tools, "run_blocking_with_progress", always_timeout)
    monkeypatch.setattr(nudge, "run_blocking_with_progress", always_timeout)

    monkeypatch.setattr(runtime, "_what_exists", lambda: (True, True))
    finish_res = asyncio.run(finish.handler({}))
    assert finish_res.get("is_error") is True
    assert "timed out" in finish_res["content"][0]["text"].lower()

    health_res = asyncio.run(check_health.handler({"prove": True}))
    assert health_res.get("is_error") is True
    assert "timed out" in health_res["content"][0]["text"].lower()

    prove_res = asyncio.run(prove_scenarios.handler({"names": ["case-0"]}))
    assert prove_res.get("is_error") is True
    assert "timed out" in prove_res["content"][0]["text"].lower()

    sg_res = asyncio.run(
        add_sg.handler(
            {
                "name": "item-added",
                "what": "the item reached the cart",
                "check": (
                    "def check(world, calls):\n"
                    "    rows = world.state()['cart']\n"
                    "    return None if len(rows) >= 1 else 'empty cart'\n"
                ),
            }
        )
    )
    assert sg_res.get("is_error") is True
    assert "timed out" in sg_res["content"][0]["text"].lower()

    kept = scenario_tools.load_scenarios(runtime.workspace)
    sub_res = asyncio.run(submit.handler(kept[0].model_dump(mode="json")))
    assert sub_res.get("is_error") is True
    assert "timed out" in sub_res["content"][0]["text"].lower()

    edit_res = asyncio.run(edit.handler({"scenario_key": kept[0].scenario_key, "name": "case-renamed"}))
    assert edit_res.get("is_error") is True
    assert "timed out" in edit_res["content"][0]["text"].lower()

    rep_res = asyncio.run(report.handler({"changed": False, "notes": "none"}))
    assert rep_res.get("is_error") is True
    assert "timed out" in rep_res["content"][0]["text"].lower()


def test_step_guard_blocks_concurrent_mutation_while_abandoned_thread_is_alive():
    import threading

    from fi.alk.harness.progress import StepGuard, StepInFlightError, run_blocking_with_progress

    guard = StepGuard("scenario admission")
    entered = threading.Event()
    release = threading.Event()
    calls: list[str] = []

    def slow_writer(tag: str) -> str:
        calls.append(tag)
        if tag == "first":
            entered.set()
            release.wait(timeout=5.0)
        return tag

    async def exercise():
        with pytest.raises(TimeoutError):
            await run_blocking_with_progress(
                slow_writer,
                "first",
                max_duration_seconds=0.05,
                keepalive_interval=0.0,
                guard=guard,
            )
        assert entered.is_set()
        assert guard.is_running()
        with pytest.raises(StepInFlightError, match="still stopping"):
            await run_blocking_with_progress(
                slow_writer,
                "second",
                max_duration_seconds=1.0,
                keepalive_interval=0.0,
                guard=guard,
            )
        assert calls == ["first"]
        release.set()
        for _ in range(100):
            if not guard.is_running():
                break
            await asyncio.sleep(0.01)
        assert not guard.is_running()
        res = await run_blocking_with_progress(
            slow_writer,
            "third",
            max_duration_seconds=1.0,
            keepalive_interval=0.0,
            guard=guard,
        )
        assert res == "third"

    try:
        asyncio.run(exercise())
    finally:
        release.set()


def test_submit_scenario_refuses_concurrent_submit_while_abandoned_writer_is_alive(tmp_path, monkeypatch):
    import threading

    from fi.alk.harness import progress, scenario_tools

    entered = threading.Event()
    release = threading.Event()
    accept_calls: list[str] = []

    def slow_accept(*args, **kwargs):
        if kwargs.get("prove_only"):
            # A proof made ahead keeps nothing; the keep below is the step a stuck thread must hold.
            return {}
        accept_calls.append(args[0]["name"])
        if len(accept_calls) == 1:
            entered.set()
            release.wait(timeout=5.0)
        return {"content": [{"type": "text", "text": "Kept"}], "is_error": False}

    runtime, _client = _live_build_runtime(tmp_path, monkeypatch, scenario_count=2)
    stage = asyncio.run(runtime._open_builder())
    submit = next(one for one in stage.spec.servers["scenarios"].tools if one.name == "submit_scenario")
    kept = scenario_tools.load_scenarios(runtime.workspace)
    base_payload = kept[0].model_dump(mode="json")
    second_payload = kept[1].model_dump(mode="json")

    monkeypatch.setattr(scenario_tools, "accept_scenario", slow_accept)
    orig_run_blocking = progress.run_blocking_with_progress

    async def short_timeout(*args, **kwargs):
        kwargs["max_duration_seconds"] = 0.05
        kwargs["keepalive_interval"] = 0.0
        return await orig_run_blocking(*args, **kwargs)

    monkeypatch.setattr(scenario_tools, "run_blocking_with_progress", short_timeout)

    async def exercise():
        first = await submit.handler(dict(base_payload))
        assert first.get("is_error") is True
        assert "timed out" in first["content"][0]["text"].lower()
        assert entered.is_set()

        second = await submit.handler(dict(second_payload))
        assert second.get("is_error") is True
        assert "still stopping" in second["content"][0]["text"].lower()
        assert accept_calls == [kept[0].name]

    try:
        asyncio.run(exercise())
    finally:
        release.set()


def test_suite_budget_seconds_scales_with_scenario_count_and_caps_below_stage_limit():
    from fi.alk.harness.progress import suite_budget_seconds

    assert suite_budget_seconds(0) == 1800.0
    assert suite_budget_seconds(20) == 1800.0
    assert suite_budget_seconds(100) > 1800.0
    assert suite_budget_seconds(100) == 3300.0
    assert suite_budget_seconds(5000) == 3400.0
    assert suite_budget_seconds(5000) < 3600.0


def test_check_health_prove_scales_budget_past_1800_for_large_suite(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from fi.alk.harness.contract import AgentContract

    seen_budgets: list[float] = []

    async def capture_budget(*args, **kwargs):
        seen_budgets.append(kwargs["max_duration_seconds"])
        return []

    monkeypatch.setattr(builder, "run_blocking_with_progress", capture_budget)
    contract = AgentContract(agent_name="demo", system_prompt_excerpt="demo")
    large_kept = [SimpleNamespace(name=f"case-{i}", scenario_key=f"case-{i}") for i in range(100)]
    b_server = builder.suite_server(
        tmp_path,
        large_kept,
        contract=contract,
        sealed=False,
    )
    check_health = next(one for one in b_server.tools if one.name == "check_health")
    res = asyncio.run(check_health.handler({"prove": True}))
    assert not res.get("is_error")
    assert len(seen_budgets) == 1
    assert seen_budgets[0] > 1800.0
    assert seen_budgets[0] == 3300.0


def test_suite_budget_cap_derives_from_authoring_max_duration_env(monkeypatch):
    from fi.alk.harness.progress import (
        AUTHORING_MAX_DURATION_ENV,
        suite_budget_cap_seconds,
        suite_budget_seconds,
    )

    monkeypatch.delenv(AUTHORING_MAX_DURATION_ENV, raising=False)
    assert suite_budget_cap_seconds() == 3400.0
    assert suite_budget_seconds(5000) == 3400.0

    for invalid in ("", "not-a-number", "0", "-100", "nan", "inf"):
        monkeypatch.setenv(AUTHORING_MAX_DURATION_ENV, invalid)
        assert suite_budget_cap_seconds() == 3400.0

    monkeypatch.setenv(AUTHORING_MAX_DURATION_ENV, "3600")
    assert suite_budget_cap_seconds() == 3400.0

    monkeypatch.setenv(AUTHORING_MAX_DURATION_ENV, "10800")
    assert suite_budget_cap_seconds() == 10600.0
    assert suite_budget_seconds(343) == 10590.0
    assert suite_budget_seconds(344) == 10600.0
    assert suite_budget_seconds(5000) == 10600.0

    monkeypatch.setenv(AUTHORING_MAX_DURATION_ENV, "1200")
    assert suite_budget_cap_seconds() == 1000.0
    assert suite_budget_seconds(0) == 1000.0
    assert suite_budget_seconds(20) == 1000.0
    assert suite_budget_seconds(5000) == 1000.0

    monkeypatch.setenv(AUTHORING_MAX_DURATION_ENV, "100")
    assert suite_budget_cap_seconds() == 60.0
    assert suite_budget_seconds(0) == 60.0
    assert suite_budget_seconds(20) == 60.0
    assert suite_budget_seconds(5000) == 60.0

    monkeypatch.setenv(AUTHORING_MAX_DURATION_ENV, "50")
    assert suite_budget_cap_seconds() == 50.0


def test_nudge_report_update_and_end_of_turn_recheck_share_one_guard(tmp_path, monkeypatch):
    import threading

    from fi.alk.harness import nudge, progress

    entered = threading.Event()
    release = threading.Event()
    calls: list[dict] = []

    def slow_report_update(*args, **kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            entered.set()
            release.wait(timeout=5.0)
        return {"passed": True, "restore_failed": []}

    runtime, _client = _live_build_runtime(tmp_path, monkeypatch, scenario_count=1)
    runtime._nudge = {
        "stage": nudge.SUITE,
        "summary": "Check suite after agent update",
        "from_version": "1",
        "to_version": "2",
    }
    nudge_stage = asyncio.run(runtime._open_builder())
    report = next(
        one for one in nudge_stage.spec.servers[nudge.NUDGE_SERVER].tools if one.name == "report_update"
    )

    monkeypatch.setattr(nudge, "report_update", slow_report_update)
    orig_run_blocking = progress.run_blocking_with_progress

    async def short_timeout(*args, **kwargs):
        kwargs["max_duration_seconds"] = 0.05
        kwargs["keepalive_interval"] = 0.0
        return await orig_run_blocking(*args, **kwargs)

    monkeypatch.setattr(nudge, "run_blocking_with_progress", short_timeout)

    async def exercise():
        res = await report.handler({"changed": True, "notes": "tool call"})
        assert res.get("is_error") is True
        assert "timed out" in res["content"][0]["text"].lower()
        assert entered.is_set()
        assert runtime._nudge_guard.is_running()

        runtime._nudge_dirty = True
        runtime._nudge_reported = {"changed": True, "notes": "after"}
        await runtime._report_again_if_written()
        assert len(calls) == 1

    try:
        asyncio.run(exercise())
    finally:
        release.set()


def test_step_guard_grace_period_raises_abandoned_and_fails_build_cleanly(tmp_path, monkeypatch):
    import threading

    from fi.alk.harness import scenario_tools
    from fi.alk.harness.failure_file import FAILURE_FILE
    from fi.alk.harness.progress import (
        StepAbandonedError,
        StepGuard,
        StepInFlightError,
        run_blocking_with_progress,
    )

    guard = StepGuard("scenario admission", grace_seconds=0.05)
    entered = threading.Event()
    release = threading.Event()

    def stuck_writer(*args, **kwargs):
        entered.set()
        release.wait(timeout=5.0)
        return {"content": [{"type": "text", "text": "Kept"}], "is_error": False}

    async def exercise_guard():
        with pytest.raises(TimeoutError):
            await run_blocking_with_progress(
                stuck_writer,
                max_duration_seconds=0.03,
                keepalive_interval=0.0,
                guard=guard,
            )
        assert entered.is_set()
        with pytest.raises(StepInFlightError, match="still stopping"):
            await run_blocking_with_progress(
                stuck_writer,
                max_duration_seconds=1.0,
                keepalive_interval=0.0,
                guard=guard,
            )
        await asyncio.sleep(0.06)
        with pytest.raises(StepAbandonedError, match="retry the build"):
            await run_blocking_with_progress(
                stuck_writer,
                max_duration_seconds=1.0,
                keepalive_interval=0.0,
                guard=guard,
            )

    try:
        asyncio.run(exercise_guard())
    finally:
        release.set()

    # Also verify a tool caller records a retryable FAILURE_FILE when StepAbandonedError hits.
    runtime, _client = _live_build_runtime(tmp_path, monkeypatch, scenario_count=1)
    stage = asyncio.run(runtime._open_builder())
    submit = next(one for one in stage.spec.servers["scenarios"].tools if one.name == "submit_scenario")
    kept = scenario_tools.load_scenarios(runtime.workspace)
    payload = kept[0].model_dump(mode="json")

    async def always_abandoned(*args, **kwargs):
        raise StepAbandonedError("Previous scenario admission is stuck and cannot be stopped; retry the build.")

    monkeypatch.setattr(scenario_tools, "run_blocking_with_progress", always_abandoned)
    res = asyncio.run(submit.handler(dict(payload)))
    assert res.get("is_error") is True
    assert "retry the build" in res["content"][0]["text"].lower()
    failure = json.loads((runtime.workspace / FAILURE_FILE).read_text(encoding="utf-8"))
    assert failure["code"] == "step_abandoned"
    assert failure["retryable"] is True
    assert "retry the build" in failure["message"].lower()


def test_step_guard_healthy_in_flight_call_is_never_abandoned_on_late_reruns():
    import threading

    from fi.alk.harness.progress import (
        StepGuard,
        StepInFlightError,
        run_blocking_with_progress,
    )

    guard = StepGuard("suite update check", grace_seconds=0.05)
    entered = threading.Event()
    release = threading.Event()
    calls: list[str] = []

    def slow_healthy(tag: str) -> str:
        calls.append(tag)
        if tag == "first":
            entered.set()
            release.wait(timeout=5.0)
        return f"ok:{tag}"

    async def exercise():
        task = asyncio.create_task(
            run_blocking_with_progress(
                slow_healthy,
                "first",
                max_duration_seconds=5.0,
                keepalive_interval=0.0,
                guard=guard,
            )
        )
        for _ in range(100):
            if entered.is_set():
                break
            await asyncio.sleep(0.01)
        assert entered.is_set()
        assert guard.is_running()

        # Two late reruns > grace_seconds apart: neither may start the abandonment clock.
        with pytest.raises(StepInFlightError, match="still running"):
            await run_blocking_with_progress(
                slow_healthy,
                "second",
                max_duration_seconds=1.0,
                keepalive_interval=0.0,
                guard=guard,
            )

        await asyncio.sleep(0.08)
        with pytest.raises(StepInFlightError, match="still running"):
            await run_blocking_with_progress(
                slow_healthy,
                "third",
                max_duration_seconds=1.0,
                keepalive_interval=0.0,
                guard=guard,
            )

        release.set()
        assert await task == "ok:first"
        assert not guard.is_running()
        assert calls == ["first"]


def test_step_guard_cancelled_hung_call_is_marked_abandoned_after_budget_and_grace():
    import threading

    from fi.alk.harness.progress import (
        StepAbandonedError,
        StepGuard,
        StepInFlightError,
        report_progress,
        run_blocking_with_progress,
    )

    guard = StepGuard("seal", grace_seconds=0.05)
    entered = threading.Event()
    release = threading.Event()
    events: list[str] = []

    def hung_seal() -> str:
        entered.set()
        for idx in range(10):
            if release.wait(timeout=0.03):
                break
            report_progress(f"tick-{idx}")
        release.wait(timeout=5.0)
        return "done"

    async def exercise():
        task = asyncio.create_task(
            run_blocking_with_progress(
                hung_seal,
                max_duration_seconds=0.1,
                on_progress=events.append,
                keepalive_message="sealing",
                keepalive_interval=0.02,
                guard=guard,
            )
        )
        for _ in range(100):
            if entered.is_set():
                break
            await asyncio.sleep(0.01)
        assert entered.is_set()

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        events_at_cancel = len(events)
        assert guard.is_running()

        with pytest.raises(StepInFlightError, match="still running"):
            await run_blocking_with_progress(
                hung_seal,
                max_duration_seconds=1.0,
                keepalive_interval=0.0,
                guard=guard,
            )

        await asyncio.sleep(0.18)
        assert len(events) == events_at_cancel

        with pytest.raises(StepAbandonedError, match="retry the build"):
            await run_blocking_with_progress(
                hung_seal,
                max_duration_seconds=1.0,
                keepalive_interval=0.0,
                guard=guard,
            )

    try:
        asyncio.run(exercise())
    finally:
        release.set()


def test_step_guard_cancelled_healthy_call_finishing_before_deadline_is_never_abandoned():
    import threading

    from fi.alk.harness.progress import (
        StepGuard,
        run_blocking_with_progress,
    )

    guard = StepGuard("seal", grace_seconds=0.05)
    entered = threading.Event()
    release = threading.Event()

    def healthy_seal(tag: str) -> str:
        if tag == "first":
            entered.set()
            release.wait(timeout=5.0)
        return f"ok:{tag}"

    async def exercise():
        task = asyncio.create_task(
            run_blocking_with_progress(
                healthy_seal,
                "first",
                max_duration_seconds=0.2,
                keepalive_interval=0.0,
                guard=guard,
            )
        )
        for _ in range(100):
            if entered.is_set():
                break
            await asyncio.sleep(0.01)
        assert entered.is_set()

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        # Healthy thread finishes before the 0.2s deadline.
        release.set()
        for _ in range(100):
            if not guard.is_running():
                break
            await asyncio.sleep(0.01)
        assert not guard.is_running()

        # Even after the original deadline + grace, the guard was never marked abandoned and rerun succeeds.
        await asyncio.sleep(0.25)
        assert guard._abandoned_at is None
        res = await run_blocking_with_progress(
            healthy_seal,
            "rerun",
            max_duration_seconds=1.0,
            keepalive_interval=0.0,
            guard=guard,
        )
        assert res == "ok:rerun"

    try:
        asyncio.run(exercise())
    finally:
        release.set()


def test_stage_open_seal_abandon_writes_failure_file_and_exits_cleanly(tmp_path, monkeypatch, capsys):
    from fi.alk.harness import hosted_chat_entrypoint
    from fi.alk.harness.failure_file import FAILURE_FILE
    from fi.alk.harness.progress import StepAbandonedError

    runtime, client = _live_build_runtime(tmp_path, monkeypatch, scenario_count=1)
    monkeypatch.setattr(runtime, "_what_exists", lambda: (True, False))
    monkeypatch.setattr(hosted_chat_entrypoint, "load_contract", lambda _ws: object())
    queued = [
        {
            "sequence": 1,
            "message_id": "cmd-open-abandon",
            "kind": "continue",
            "payload": {"content": "start"},
        }
    ]

    async def fake_commands():
        return queued

    async def fake_status():
        return {"state": "running"}

    monkeypatch.setattr(client, "commands", fake_commands, raising=False)
    monkeypatch.setattr(client, "status", fake_status, raising=False)

    async def always_abandoned(*args, **kwargs):
        raise StepAbandonedError("Previous environment seal is stuck and cannot be stopped; retry the build.")

    monkeypatch.setattr(hosted_chat_entrypoint, "run_blocking_with_progress", always_abandoned)

    asyncio.run(asyncio.wait_for(runtime.run(), timeout=5.0))

    captured = capsys.readouterr()
    assert "Traceback" not in captured.err
    assert "Traceback" not in captured.out
    assert runtime.stopping.is_set()

    failure_path = runtime.workspace / FAILURE_FILE
    assert failure_path.is_file()
    failure = json.loads(failure_path.read_text(encoding="utf-8"))
    assert failure["code"] == "step_abandoned"
    assert failure["retryable"] is True

    chat_errors = [
        ev for ev in client.events
        if ev.get("kind") == "assistant_message"
    ]
    assert len(chat_errors) == 1
    assert (chat_errors[0].get("payload") or {}).get("error") == "step_abandoned"
    completed = [ev for ev in client.events if ev.get("kind") == "turn_completed"]
    assert len(completed) == 1
    assert (completed[0].get("payload") or {}).get("outcome") == "failed"


def test_land_on_turn_complete_skips_save_publish_and_submit_checkpoints_until_turn_end(
    tmp_path, monkeypatch
):
    client = BuilderClient()
    runtime = _runtime(tmp_path, client, monkeypatch, closing=True)
    assert runtime._land_on_turn_complete is False
    runtime._mint_published()

    reseal_calls: list[Path] = []
    monkeypatch.setattr(
        "fi.alk.harness.bundle_author_v2.reseal_scenarios",
        lambda root, **_kwargs: reseal_calls.append(root),
    )

    save_tool = next(
        spec
        for spec in runtime._builder_platform_server().tools
        if spec.name == "save_changes"
    )
    tool_replies: list[dict] = []

    class VariationsConversation(EditingConversation):
        async def say(self, message, on_event=None):
            self.messages.append(message)
            for idx in (1, 2):
                folder = self.workspace / "scenarios" / f"var_{idx}"
                folder.mkdir(parents=True)
                (folder / "scenario.json").write_text("{}", encoding="utf-8")
                on_event(
                    RuntimeEvent(
                        kind="tool",
                        tool="mcp__scenarios__submit_scenario",
                        detail={"call_id": f"s{idx}"},
                    )
                )
            tool_replies.append(await save_tool.handler({"force": True}))
            on_event(
                RuntimeEvent(
                    kind="text",
                    text="Wrote 2 variations.",
                    detail={"stage": "builder"},
                )
            )

    runtime.conversation = VariationsConversation(tmp_path, writes=False)
    _turn(
        runtime,
        {
            "content": "write 2 variations",
            "from_platform": True,
            "land_on_turn_complete": True,
        },
    )

    assert runtime._land_on_turn_complete is False
    assert runtime._restart_after_turn is True
    assert runtime.stopping.is_set()
    assert len(tool_replies) == 1
    assert tool_replies[0].get("is_error") is False
    assert json.loads(tool_replies[0]["content"][0]["text"]) == {
        "applied": True,
        "deferred_to_turn_end": True,
        "message": "Kept in this workspace; the platform takes these scenarios when this turn finishes.",
    }
    assert reseal_calls == []
    assert client.published == []
    assert _reply(client) == "Wrote 2 variations."
    assert "not yet under Unsaved changes" not in _reply(client)
    # One pre-turn journal checkpoint and one final checkpoint before turn_completed;
    # both mid-turn submit_scenario checkpoints and publish checkpoints are skipped.
    assert client.checkpoints == 2
    assert [
        e["payload"]["tool"]
        for e in client.events
        if e["kind"] == "tool_started"
    ] == ["submit_scenario", "submit_scenario"]
    committed = [e for e in client.events if e["kind"] == "checkpoint_committed"]
    assert len(committed) == 1
    kinds = [e["kind"] for e in client.events]
    assert kinds[-2:] == ["checkpoint_committed", "turn_completed"]
    assert client.events[-1]["payload"]["outcome"] == "success"


def test_land_on_turn_complete_false_or_omitted_preserves_save_publish_and_checkpoints(
    tmp_path, monkeypatch
):
    client = BuilderClient()
    runtime = _runtime(tmp_path, client, monkeypatch)
    runtime._mint_published()

    reseal_calls: list[Path] = []
    monkeypatch.setattr(
        "fi.alk.harness.bundle_author_v2.reseal_scenarios",
        lambda root, **_kwargs: reseal_calls.append(root),
    )

    save_tool = next(
        spec
        for spec in runtime._builder_platform_server().tools
        if spec.name == "save_changes"
    )

    class NormalSubmitConversation(EditingConversation):
        async def say(self, message, on_event=None):
            self.messages.append(message)
            folder = self.workspace / "scenarios" / "late_driver"
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "scenario.json").write_text("{}", encoding="utf-8")
            on_event(
                RuntimeEvent(
                    kind="tool",
                    tool="mcp__scenarios__submit_scenario",
                    detail={"call_id": "s1"},
                )
            )
            on_event(
                RuntimeEvent(
                    kind="text",
                    text="Added one.",
                    detail={"stage": "builder"},
                )
            )

    # First simulate an earlier turn that set _land_on_turn_complete=True, then confirm a
    # subsequent command omitting land_on_turn_complete resets it and runs normally.
    runtime._land_on_turn_complete = True
    runtime.conversation = NormalSubmitConversation(tmp_path, writes=False)
    asyncio.run(
        runtime._handle(
            {
                "sequence": 1,
                "message_id": "m-normal",
                "kind": "user_message",
                "payload": {"content": "add one", "from_platform": True},
            }
        )
    )

    assert runtime._land_on_turn_complete is False
    assert not runtime.stopping.is_set()
    assert len(reseal_calls) == 1
    assert len(client.published) == 1
    assert "Put under Unsaved changes: added #41 late_driver" in _reply(client)
    # Pre-turn + mid-turn submit_scenario + publish + final checkpoint = 4 checkpoints.
    assert client.checkpoints == 4
    committed = [e for e in client.events if e["kind"] == "checkpoint_committed"]
    assert len(committed) == 2

    # Direct save_changes tool call also reseals and publishes when flag is False.
    (tmp_path / "scenarios" / "late_driver" / "scenario.json").write_text('{"v": 2}')
    saved = asyncio.run(save_tool.handler({}))
    assert saved.get("is_error") is False
    saved_body = json.loads(saved["content"][0]["text"])
    assert saved_body["applied"] is True
    assert "deferred_to_turn_end" not in saved_body
    assert len(reseal_calls) == 2
    assert len(client.published) == 2


def test_land_on_turn_complete_still_checkpoints_non_submit_writing_tools(
    tmp_path, monkeypatch
):
    client = BuilderClient()
    runtime = _runtime(tmp_path, client, monkeypatch)
    runtime._land_on_turn_complete = True
    queue: asyncio.Queue = asyncio.Queue()
    for name in ("submit_scenario", "edit_scenario"):
        queue.put_nowait(
            RuntimeEvent(
                kind="tool", tool=f"mcp__scenarios__{name}", detail={"call_id": name}
            )
        )
    queue.put_nowait(None)

    asyncio.run(
        runtime._pump_events(
            queue,
            assistant_message_id="a-1",
            fallback_invocation_id="turn-1",
            emitted_text=[],
            turn_failures=[],
        )
    )

    assert client.checkpoints == 1
    committed = [e for e in client.events if e["kind"] == "checkpoint_committed"]
    assert len(committed) == 1


def test_land_on_turn_complete_stops_runtime_and_never_leaks_variations_into_queued_turn(
    tmp_path, monkeypatch
):
    client = BuilderClient()
    runtime = _runtime(tmp_path, client, monkeypatch, closing=True)
    runtime._mint_published()

    reseal_calls: list[Path] = []
    monkeypatch.setattr(
        "fi.alk.harness.bundle_author_v2.reseal_scenarios",
        lambda root, **_kwargs: reseal_calls.append(root),
    )

    queued = [
        {
            "sequence": 1,
            "message_id": "m-variations",
            "kind": "user_message",
            "payload": {
                "content": "write 1 variation",
                "from_platform": True,
                "land_on_turn_complete": True,
            },
        },
        {
            "sequence": 2,
            "message_id": "m-followup",
            "kind": "user_message",
            "payload": {"content": "list scenarios"},
        },
    ]

    async def fake_commands():
        return queued

    monkeypatch.setattr(client, "commands", fake_commands, raising=False)

    class QueuedFollowupConversation(EditingConversation):
        async def say(self, message, on_event=None):
            self.messages.append(message)
            if len(self.messages) == 1:
                folder = self.workspace / "scenarios" / "one-var1"
                folder.mkdir(parents=True)
                (folder / "scenario.json").write_text("{}", encoding="utf-8")
                on_event(
                    RuntimeEvent(
                        kind="text",
                        text="Wrote 1 variation.",
                        detail={"stage": "builder"},
                    )
                )
            else:
                on_event(
                    RuntimeEvent(
                        kind="text",
                        text="Listed scenarios.",
                        detail={"stage": "builder"},
                    )
                )

    runtime.conversation = QueuedFollowupConversation(tmp_path, writes=False)

    asyncio.run(asyncio.wait_for(runtime.run(), timeout=5.0))

    assert runtime.stopping.is_set()
    assert runtime._restart_after_turn is True
    assert runtime._land_on_turn_complete is False
    # Sandbox exits right after turn_completed so queued Turn 2 starts on a fresh workspace
    # and never sees or publishes private Epoch variations left on disk.
    assert len(runtime.conversation.messages) == 1
    assert client.command_watermark == 1
    assert reseal_calls == []
    assert client.published == []
    assert _reply(client) == "Wrote 1 variation."
    assert "not yet under Unsaved changes" not in _reply(client)
    assert "Put under Unsaved changes" not in _reply(client)
    completed = [e for e in client.events if e["kind"] == "turn_completed"]
    assert len(completed) == 1
    assert completed[0]["payload"]["command_message_id"] == "m-variations"
    assert completed[0]["payload"]["outcome"] == "success"
    kinds = [e["kind"] for e in client.events]
    assert kinds[-2:] == ["checkpoint_committed", "turn_completed"]


def test_land_on_turn_complete_failed_turn_still_stops_runtime_and_resets_flag(
    tmp_path, monkeypatch
):
    client = BuilderClient()
    runtime = _runtime(tmp_path, client, monkeypatch, closing=True)
    runtime._mint_published()

    queued = [
        {
            "sequence": 1,
            "message_id": "m-variations-fail",
            "kind": "user_message",
            "payload": {
                "content": "write 1 variation",
                "from_platform": True,
                "land_on_turn_complete": True,
            },
        },
        {
            "sequence": 2,
            "message_id": "m-followup",
            "kind": "user_message",
            "payload": {"content": "list scenarios"},
        },
    ]

    async def fake_commands():
        return queued

    monkeypatch.setattr(client, "commands", fake_commands, raising=False)

    class FailingVariationsConversation(EditingConversation):
        async def say(self, message, on_event=None):
            self.messages.append(message)
            folder = self.workspace / "scenarios" / "one-var1"
            folder.mkdir(parents=True)
            (folder / "scenario.json").write_text("{}", encoding="utf-8")
            raise RuntimeError("provider boom")

    runtime.conversation = FailingVariationsConversation(tmp_path, writes=False)

    asyncio.run(asyncio.wait_for(runtime.run(), timeout=5.0))

    assert runtime.stopping.is_set()
    assert runtime._restart_after_turn is True
    assert runtime._land_on_turn_complete is False
    assert len(runtime.conversation.messages) == 1
    assert client.command_watermark == 1
    assert client.published == []
    completed = [e for e in client.events if e["kind"] == "turn_completed"]
    assert len(completed) == 1
    assert completed[0]["payload"]["command_message_id"] == "m-variations-fail"
    assert completed[0]["payload"]["outcome"] == "failed"



@pytest.mark.parametrize("ending", ["raised", "turn_failures"])
def test_failed_turn_replays_the_actual_error_detail(tmp_path, monkeypatch, ending):
    async def act(stage):
        if ending == "raised":
            raise RuntimeError("Provider quota exceeded")
        stage.emit_event(
            RuntimeEvent(kind="done", detail={"outcome": "failed", "error": "Provider quota exceeded"})
        )

    _runtime, client, _conversation, _asked = _rebuild(
        tmp_path, monkeypatch, "suite", act, redeliver=True
    )
    endings = [e["payload"] for e in client.events if e["kind"] == "turn_completed"]
    assert len(endings) == 2 and endings[0] == endings[1]
    assert "quota exceeded" in endings[0]["message"]
    assert endings[0]["error"]


def test_failed_adaptation_ends_before_automatic_continuation(tmp_path, monkeypatch):
    from unittest.mock import Mock

    from fi.alk.harness.adaptation.workbench import RESULT, Workbench

    async def act(stage):
        return None

    runtime, _client, _conversation, _asked = _rebuild(tmp_path, monkeypatch, "suite", act)
    bench = Workbench.__new__(Workbench)
    bench.output = runtime.workspace
    bench.done = False
    bench.releases = []
    bench.finished_marker = None
    bench.proof = None
    bench.conflicts = []
    runtime.workbench = bench
    monkeypatch.setattr(runtime, "_adapting", lambda: True)
    runtime._turn_acknowledged_through = 4
    asyncio.run(runtime._fail_turn({}, "m-failed", "a-failed", "inv-failed",
                                   "Provider quota exceeded", "stage_failed"))
    assert bench.done
    result = json.loads((runtime.workspace / RESULT).read_text())
    assert result["failure"]["code"] == "model_call_failed"
    assert "quota exceeded" in result["failure"]["message"]
    runtime._retry_at = 0
    runtime._what_exists = Mock(side_effect=AssertionError("must not re-check after failure"))
    assert asyncio.run(runtime._carry_on()) is False
    # Reopening the failed workbench restores its terminal state.
    bench.done = False
    bench._restore()
    assert bench.done


def test_an_unreadable_cli_reply_is_reported_in_words(tmp_path, monkeypatch, capsys):
    """TH-14896: the SDK's CLIJSONDecodeError reaches the person as a reason, not a class name or
    the CLI's raw line; the detail stays in the sandbox log."""
    from claude_agent_sdk import CLIJSONDecodeError

    async def act(stage):
        raise CLIJSONDecodeError(
            '{"type":"user","message":{"content":"' + "x" * 200,
            ValueError("Buffer size 1048577 exceeds limit 1048576"),
        )

    _runtime, client, _conversation, _asked = _rebuild(tmp_path, monkeypatch, "suite", act)

    reply = next(
        e for e in client.events if e["kind"] == "assistant_message" and e["payload"].get("error")
    )
    assert reply["payload"]["text"] == (
        "I couldn't complete that turn: the builder's reply couldn't be read."
    )
    assert reply["payload"]["error"] == "CLIJSONDecodeError"
    ending = next(e["payload"] for e in client.events if e["kind"] == "turn_completed")
    assert "Failed to decode JSON" not in ending["message"]
    assert "Failed to decode JSON" in capsys.readouterr().err


def test_turn_ending_persisted_and_replays_assistant_message_after_emit_failure(
    tmp_path: Path,
) -> None:
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from fi.alk.harness.hosted_chat_entrypoint import _TURN_ENDINGS, HostedChatRuntime

    emitted: list[tuple[str, dict]] = []
    fail_once = {"assistant": True}

    class FlakyAssistantClient:
        def __init__(self) -> None:
            self.turn_context: dict = {}

        async def emit(self, event_type: str, **kwargs):
            emitted.append((event_type, kwargs))
            if event_type == "assistant_message" and fail_once["assistant"]:
                fail_once["assistant"] = False
                raise RuntimeError("transient transport failure")

    def _make_session() -> HostedChatRuntime:
        session = object.__new__(HostedChatRuntime)
        session.workspace = tmp_path
        session.job = {}
        session.client = FlakyAssistantClient()
        session.conversation = SimpleNamespace(
            stage_name="build",
            stage=None,
            say=AsyncMock(return_value=None),
        )
        session._turn_acknowledged_through = 0
        session._tool_names = []
        session._turn_message_id = ""
        session._terminal_turn_failure = ""
        session._last_health = ""
        session._failed_turns = 1
        session._partial_turns = 1
        session._last_failure_error = "prev"
        session._endings = None
        session._loose_ending_paths = set()
        session._pending_endings = {}
        session._nudge = None
        session._from_platform = False
        session._control_only = lambda: False
        session._build_finished_stamp = lambda: None
        session._progress_mark = lambda: None
        session._publish_if_changed = AsyncMock(return_value=("", False))
        session._review_line = lambda: ""
        session._report_again_if_written = AsyncMock(return_value=None)
        session._overview = AsyncMock(return_value={})
        session._close_with_proof_counts = lambda text, _before: text
        session._closing_status = lambda _overview: "All checks green."
        session._checkpoint = AsyncMock(return_value={})
        session._turn_usage = lambda: {"input_tokens": 120, "output_tokens": 30}
        session._read_journal = lambda: (
            json.loads((tmp_path / ".chat-journal.json").read_text(encoding="utf-8"))
            if (tmp_path / ".chat-journal.json").is_file()
            else {}
        )
        session._write_journal = lambda j: (tmp_path / ".chat-journal.json").write_text(
            json.dumps(j), encoding="utf-8"
        )
        session._load_turn_endings = lambda _default: (
            (
                json.loads((tmp_path / _TURN_ENDINGS).read_text(encoding="utf-8"))
                if (tmp_path / _TURN_ENDINGS).is_file()
                else {}
            ),
            set(),
        )
        session._consolidate_ending_shards = lambda: None
        session._write_dotfile = lambda name, payload: (tmp_path / name).write_text(
            json.dumps(payload), encoding="utf-8"
        )
        session._read_dotfile = lambda name, default: (
            json.loads((tmp_path / name).read_text(encoding="utf-8"))
            if (tmp_path / name).is_file()
            else default
        )
        session._pump_events = AsyncMock(return_value=None)
        session._turn_until_interrupted = AsyncMock(return_value=None)
        return session

    session = _make_session()
    with pytest.raises(RuntimeError, match="transient transport failure"):
        asyncio.run(
            session._run_command(
                sequence=7,
                message_id="msg-durable-1",
                payload={"text": "check status"},
            )
        )

    saved_endings = json.loads((tmp_path / _TURN_ENDINGS).read_text(encoding="utf-8"))
    assert "msg-durable-1" in saved_endings
    assert saved_endings["msg-durable-1"]["outcome"] == "success"
    assert saved_endings["msg-durable-1"]["final_text"] == "All checks green."
    first_assistant_id = saved_endings["msg-durable-1"]["assistant_message_id"]
    assert first_assistant_id
    assert (
        json.loads((tmp_path / ".chat-journal.json").read_text(encoding="utf-8"))[
            "msg-durable-1"
        ]
        == "completed"
    )

    emitted.clear()
    restarted = _make_session()
    asyncio.run(
        restarted._run_command(
            sequence=7,
            message_id="msg-durable-1",
            payload={"text": "check status"},
        )
    )
    event_types = [etype for etype, _ in emitted]
    assert event_types == ["assistant_message", "turn_completed"]
    assert emitted[0][1]["message_id"] == first_assistant_id
    assert emitted[0][1]["payload"]["text"] == "All checks green."
    assert emitted[1][1]["payload"]["replayed"] is True
    assert "final_text" not in emitted[1][1]["payload"]


def test_merge_usage_combines_prior_and_retry_spend() -> None:
    from fi.alk.harness.hosted_chat_entrypoint import _merge_usage

    prior = {
        "tokens_in": 1200,
        "tokens_out": 300,
        "usd": 0.012345,
        "unpriced_turns": 1,
        "models": ["gpt-4o-mini"],
    }
    current = {
        "tokens_in": 800,
        "tokens_out": 200,
        "usd": 0.007655,
        "unpriced_turns": 0,
        "models": ["claude-sonnet-4-5", "gpt-4o-mini"],
    }
    merged = _merge_usage(prior, current)
    assert merged["tokens_in"] == 2000
    assert merged["tokens_out"] == 500
    assert merged["usd"] == 0.02
    assert merged["unpriced_turns"] == 1
    assert merged["models"] == ["claude-sonnet-4-5", "gpt-4o-mini"]
    assert _merge_usage(None, current) == current


def test_retried_turn_reports_cumulative_usage_across_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from fi.alk.harness import hosted_chat_entrypoint as hce
    from fi.alk.harness import spend

    emitted: list[tuple[str, dict[str, Any]]] = []

    class _StubClient:
        capabilities = SimpleNamespace(conversation_id="conv-spend-1")
        turn_context: dict[str, Any] = {}

        async def emit(self, event_type: str, **kwargs: Any) -> None:
            emitted.append((event_type, kwargs))

        async def checkpoint(self, _ws: Path, **_kwargs: Any) -> dict[str, Any]:
            return {"stored": True}

    def _make_runtime() -> hce.HostedChatRuntime:
        rt = hce.HostedChatRuntime.__new__(hce.HostedChatRuntime)
        rt.workspace = tmp_path
        rt.job = {}
        rt.client = _StubClient()
        rt.conversation = SimpleNamespace(
            stage_name="builder",
            stage=None,
            say=AsyncMock(return_value=None),
        )
        rt._checkpoint_lock = asyncio.Lock()
        rt._last_tool_checkpoint_at = None
        rt._tool_checkpoint_debounce_seconds = 60.0
        rt._turn_acknowledged_through = 0
        rt._tool_names = []
        rt._turn_message_id = ""
        rt._turn_spent = {"stages": [], "total_usd": 0.0, "unpriced_turns": 0}
        rt._turn_prior_usage = None
        rt._terminal_turn_failure = ""
        rt._last_health = ""
        rt._failed_turns = 0
        rt._partial_turns = 0
        rt._last_failure_error = ""
        rt._endings = None
        rt._loose_ending_paths = set()
        rt._pending_endings = {}
        rt._nudge = None
        rt._from_platform = False
        rt._control_only = lambda: False  # type: ignore[method-assign]
        rt._record_provider_session = lambda: False  # type: ignore[method-assign]
        rt._build_finished_stamp = lambda: None  # type: ignore[method-assign]
        rt._progress_mark = lambda: None  # type: ignore[method-assign]
        rt._publish_if_changed = AsyncMock(return_value=("", False))
        rt._review_line = lambda: ""  # type: ignore[method-assign]
        rt._report_again_if_written = AsyncMock(return_value=None)
        rt._overview = AsyncMock(return_value={})
        rt._close_with_proof_counts = lambda text, _before: text
        rt._closing_status = lambda _overview: "Done."
        rt._consolidate_ending_shards = lambda: None  # type: ignore[method-assign]
        rt._pump_events = AsyncMock(return_value=None)
        rt._turn_until_interrupted = AsyncMock(return_value=None)
        return rt

    # Attempt 1: journal is "started", spend accrues, real _checkpoint persists spend.
    attempt1 = _make_runtime()
    attempt1._turn_message_id = "msg-retry-1"
    attempt1._write_journal({"msg-retry-1": "started"})
    attempt1_snap = {
        "stages": [
            {
                "stage": "builder",
                "tokens_in": 1000,
                "tokens_out": 250,
                "model_turns": {"gpt-4o": 1},
            }
        ],
        "total_usd": 0.015,
        "unpriced_turns": 0,
    }
    monkeypatch.setattr(spend, "snapshot", lambda: attempt1_snap)
    asyncio.run(attempt1._checkpoint(force=True))
    assert (tmp_path / hce._TURN_SPEND).is_file()

    # Restart: drive through _run_command; retry adds spend and reports total.
    empty_snap = {"stages": [], "total_usd": 0.0, "unpriced_turns": 0}
    attempt2_snap = {
        "stages": [
            {
                "stage": "builder",
                "tokens_in": 500,
                "tokens_out": 150,
                "model_turns": {"claude-sonnet-4-5": 1},
            }
        ],
        "total_usd": 0.010,
        "unpriced_turns": 0,
    }
    snaps = iter([empty_snap, attempt2_snap, attempt2_snap])
    monkeypatch.setattr(spend, "snapshot", lambda: next(snaps, attempt2_snap))

    restarted = _make_runtime()
    asyncio.run(
        restarted._run_command(
            sequence=2,
            message_id="msg-retry-1",
            payload={"text": "continue"},
        )
    )

    completed = [kw["payload"] for et, kw in emitted if et == "turn_completed"]
    assert len(completed) == 1
    usage = completed[0]["usage"]
    assert usage["tokens_in"] == 1500
    assert usage["tokens_out"] == 400
    assert usage["usd"] == 0.025
    assert usage["models"] == ["claude-sonnet-4-5", "gpt-4o"]
    assert not (tmp_path / hce._TURN_SPEND).exists()


def test_second_restart_interrupted_turn_reports_prior_usage_and_clears_spend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from fi.alk.harness import hosted_chat_entrypoint as hce
    from fi.alk.harness import spend

    emitted: list[tuple[str, dict[str, Any]]] = []
    saved_sessions: list[list[dict[str, Any]]] = []

    class _StubClient:
        capabilities = SimpleNamespace(conversation_id="conv-spend-2")

        def __init__(self, turn_context: dict[str, Any] | None = None) -> None:
            self.turn_context: dict[str, Any] = dict(turn_context or {})

        async def emit(self, event_type: str, **kwargs: Any) -> None:
            emitted.append((event_type, kwargs))

        async def checkpoint(self, _ws: Path, **_kwargs: Any) -> dict[str, Any]:
            return {"stored": True}

        async def append_session(
            self, _key: dict[str, str], entries: list[dict[str, Any]]
        ) -> None:
            saved_sessions.append(entries)

        async def load_session(self, _key: dict[str, str]) -> dict[str, Any]:
            return {"entries": [e for batch in saved_sessions for e in batch]}

    def _make_runtime(
        *,
        control_only: bool = False,
        from_platform: bool = False,
        turn_context: dict[str, Any] | None = None,
    ) -> hce.HostedChatRuntime:
        rt = hce.HostedChatRuntime.__new__(hce.HostedChatRuntime)
        rt.workspace = tmp_path
        rt.job = {}
        rt.client = _StubClient(turn_context)
        rt.conversation = SimpleNamespace(stage_name="builder", stage=None)
        rt._checkpoint_lock = asyncio.Lock()
        rt._last_tool_checkpoint_at = None
        rt._tool_checkpoint_debounce_seconds = 60.0
        rt._turn_message_id = ""
        rt._turn_spent = {"stages": [], "total_usd": 0.0, "unpriced_turns": 0}
        rt._turn_prior_usage = None
        rt._endings = None
        rt._loose_ending_paths = set()
        rt._pending_endings = {}
        rt._skipped_endings = set()
        rt._checkpointed_journal = {}
        rt._nudge = None
        rt._tool_names = {}
        rt._from_platform = from_platform
        rt._land_on_turn_complete = False
        rt._restart_after_turn = False
        rt._control_only = lambda: control_only  # type: ignore[method-assign]
        rt._record_provider_session = lambda: False  # type: ignore[method-assign]
        rt._consolidate_ending_shards = lambda: None  # type: ignore[method-assign]
        return rt

    # Control-only _checkpoint records in-progress spend via _record_turn_spend,
    # ignores malformed entries, and _restore_coordinator_state reloads it cleanly.
    rt = _make_runtime(control_only=True)
    rt._turn_message_id = "msg-retry-2"
    rt._write_journal({"msg-retry-2": "started"})
    rt._write_dotfile(
        hce._TURN_SPEND,
        {"msg-bad": {"usd": "not-a-number"}},
    )
    ctrl_snap = {
        "stages": [
            {
                "stage": "builder",
                "tokens_in": 900,
                "tokens_out": 100,
                "model_turns": {"gpt-4o": 1},
            }
        ],
        "total_usd": 0.012,
        "unpriced_turns": 0,
    }
    monkeypatch.setattr(spend, "snapshot", lambda: ctrl_snap)
    asyncio.run(rt._checkpoint(force=True))
    saved_spend = saved_sessions[-1][0]["files"][hce._TURN_SPEND]
    assert list(saved_spend.keys()) == ["msg-retry-2"]
    assert saved_spend["msg-retry-2"]["tokens_in"] == 900
    assert saved_spend["msg-retry-2"]["tokens_out"] == 100
    assert saved_spend["msg-retry-2"]["usd"] == 0.012
    assert saved_spend["msg-retry-2"]["models"] == ["gpt-4o"]
    (tmp_path / hce._TURN_SPEND).unlink()
    asyncio.run(rt._restore_coordinator_state())
    restored_spend = rt._read_turn_spend()
    assert list(restored_spend.keys()) == ["msg-retry-2"]
    assert restored_spend["msg-retry-2"]["tokens_in"] == 900

    # Second restart hits state == "retried": emits interrupted ending with prior usage.
    rt._write_journal({"msg-retry-2": "retried"})
    empty_snap = {"stages": [], "total_usd": 0.0, "unpriced_turns": 0}
    monkeypatch.setattr(spend, "snapshot", lambda: empty_snap)
    rt2 = _make_runtime(control_only=False)
    asyncio.run(
        rt2._run_command(
            sequence=3,
            message_id="msg-retry-2",
            payload={"text": "continue"},
        )
    )
    completed = [kw["payload"] for et, kw in emitted if et == "turn_completed"]
    assert len(completed) == 1
    assert completed[0]["interrupted"] is True
    assert completed[0]["outcome"] == "interrupted"
    assert completed[0]["usage"]["tokens_in"] == 900
    assert completed[0]["usage"]["usd"] == 0.012
    assert not (tmp_path / hce._TURN_SPEND).exists()

    # Build-over redelivery clears in-progress spend locally and in coordinator_state.
    rt_active = _make_runtime(control_only=True)
    rt_active._turn_message_id = "msg-over-1"
    rt_active._write_journal({"msg-over-1": "started"})
    monkeypatch.setattr(spend, "snapshot", lambda: ctrl_snap)
    asyncio.run(rt_active._checkpoint(force=True))
    assert "msg-over-1" in saved_sessions[-1][0]["files"][hce._TURN_SPEND]
    assert (tmp_path / hce._TURN_SPEND).is_file()

    rt_over = _make_runtime(
        control_only=True,
        from_platform=True,
        turn_context={"status": {"state": "canceled"}},
    )
    asyncio.run(
        rt_over._run_command(
            sequence=4,
            message_id="msg-over-1",
            payload={"text": "build"},
        )
    )
    assert emitted[-1][0] == "turn_completed"
    assert emitted[-1][1]["payload"] == {
        "command_message_id": "msg-over-1",
        "ignored": "the build is over",
    }
    assert not (tmp_path / hce._TURN_SPEND).exists()
    assert hce._TURN_SPEND not in saved_sessions[-1][0]["files"]
    asyncio.run(rt_over._restore_coordinator_state())
    assert rt_over._read_turn_spend() == {}


def test_failed_turn_persists_ending_before_assistant_message_emit(
    tmp_path, monkeypatch
):
    from fi.alk.harness import hosted_chat_entrypoint as hce
    from fi.alk.harness import spend

    monkeypatch.setattr(spend, "_stages", {})

    class FlakyFailureClient(BuilderClient):
        def __init__(self) -> None:
            super().__init__()
            self.failed_once = False

        async def emit(self, kind, **kwargs):
            if kind == "assistant_message" and not self.failed_once:
                self.failed_once = True
                raise ConversationTransportError("assistant delivery failed")
            return await super().emit(kind, **kwargs)

    class FailingSpendConversation(EditingConversation):
        async def say(self, message, on_event=None):
            spend.record(
                "builder", 0.02, turns=1, models={"m2"}, tokens_in=40, tokens_out=6
            )
            raise RuntimeError("provider failure")

    class MustNotRunConversation(EditingConversation):
        async def say(self, message, on_event=None):
            raise AssertionError("redelivered failed turn must replay instead of rerun")

    client = FlakyFailureClient()
    runtime = _runtime(tmp_path, client, monkeypatch)
    runtime.conversation = FailingSpendConversation(tmp_path, writes=False)

    with pytest.raises(ConversationTransportError, match="assistant delivery failed"):
        _turn(runtime, {"content": "hello"})

    saved_endings = json.loads(
        (tmp_path / hce._TURN_ENDINGS).read_text(encoding="utf-8")
    )
    assert saved_endings["m-1"]["outcome"] == "failed"
    assert saved_endings["m-1"]["usage"]["usd"] == 0.02

    monkeypatch.setattr(spend, "_stages", {})
    client.events.clear()
    restarted = _runtime(tmp_path, client, monkeypatch)
    restarted.conversation = MustNotRunConversation(tmp_path, writes=False)
    _turn(restarted, {"content": "hello"})

    completed = [e["payload"] for e in client.events if e["kind"] == "turn_completed"]
    assert len(completed) == 1
    assert completed[0]["outcome"] == "failed"
    assert completed[0]["replayed"] is True
    assert completed[0]["usage"]["usd"] == 0.02


def test_interrupted_turn_persists_ending_before_turn_interrupted_emit(
    tmp_path, monkeypatch
):
    from fi.alk.harness import hosted_chat_entrypoint as hce
    from fi.alk.harness import spend

    monkeypatch.setattr(spend, "_stages", {})

    class FlakyInterruptClient(BuilderClient):
        def __init__(self) -> None:
            super().__init__()
            self.failed_once = False

        async def emit(self, kind, **kwargs):
            if kind == "turn_interrupted" and not self.failed_once:
                self.failed_once = True
                raise ConversationTransportError("interrupt delivery failed")
            return await super().emit(kind, **kwargs)

    class MustNotRunConversation(EditingConversation):
        async def say(self, message, on_event=None):
            raise AssertionError(
                "redelivered interrupted turn must replay instead of rerun"
            )

    client = FlakyInterruptClient()
    runtime = _runtime(tmp_path, client, monkeypatch)
    runtime.conversation = SpendingConversation(tmp_path, writes=False)

    async def fake_turn_until_interrupted(turn, *, command_sequence):
        await turn
        return {"kind": "interrupt", "message_id": "int-1"}

    monkeypatch.setattr(runtime, "_turn_until_interrupted", fake_turn_until_interrupted)

    with pytest.raises(ConversationTransportError, match="interrupt delivery failed"):
        _turn(runtime, {"content": "hello"})

    saved_endings = json.loads(
        (tmp_path / hce._TURN_ENDINGS).read_text(encoding="utf-8")
    )
    assert saved_endings["m-1"]["outcome"] == "interrupted"
    assert saved_endings["m-1"]["usage"]["usd"] == 0.02

    monkeypatch.setattr(spend, "_stages", {})
    client.events.clear()
    restarted = _runtime(tmp_path, client, monkeypatch)
    restarted.conversation = MustNotRunConversation(tmp_path, writes=False)
    _turn(restarted, {"content": "hello"})

    completed = [e["payload"] for e in client.events if e["kind"] == "turn_completed"]
    assert len(completed) == 1
    assert completed[0]["outcome"] == "interrupted"
    assert completed[0]["replayed"] is True
    assert completed[0]["usage"]["usd"] == 0.02


def test_lost_automatic_continuation_ending_is_replayed_after_restart(
    tmp_path, monkeypatch
):
    from fi.alk.harness import hosted_chat_entrypoint as hce
    from fi.alk.harness import spend

    monkeypatch.setattr(spend, "_stages", {})

    class MustNotRunConversation(EditingConversation):
        async def say(self, message, on_event=None):
            raise AssertionError(
                "replayed continuation ending must not start a new model turn"
            )

    client = LosingClient(control_only=True)
    runtime = _runtime(tmp_path, client, monkeypatch)
    runtime.conversation = SpendingConversation(tmp_path, writes=False)

    with pytest.raises(ConversationTransportError):
        asyncio.run(runtime._run_continuation("carry on"))

    pending_id = runtime._read_pending_continuation()
    assert pending_id
    assert (tmp_path / hce._PENDING_CONTINUATION).is_file()

    # Fresh sandbox restores coordinator state and replays the lost ending even if the build ended.
    fresh = tmp_path / "restarted"
    fresh.mkdir()
    monkeypatch.setattr(spend, "_stages", {})
    client.events.clear()
    restarted = _runtime(fresh, client, monkeypatch)
    asyncio.run(restarted._restore_coordinator_state())
    assert restarted._read_pending_continuation() == pending_id
    restarted.conversation = MustNotRunConversation(fresh, writes=False)
    monkeypatch.setattr(restarted, "_build_is_over", lambda: True)

    assert asyncio.run(restarted._carry_on()) is True

    completed = [e["payload"] for e in client.events if e["kind"] == "turn_completed"]
    assert len(completed) == 1
    assert completed[0]["command_message_id"] == pending_id
    assert completed[0]["outcome"] == "success"
    assert completed[0]["replayed"] is True
    assert completed[0]["usage"]["usd"] == 0.02
    assert not (fresh / hce._PENDING_CONTINUATION).exists()
    assert asyncio.run(restarted._replay_pending_continuation()) is False


def test_successful_continuation_clears_marker_in_checkpoint_and_does_not_replay(
    tmp_path, monkeypatch
):
    from fi.alk.harness import hosted_chat_entrypoint as hce
    from fi.alk.harness import spend

    monkeypatch.setattr(spend, "_stages", {})
    client = LosingClient(control_only=True)
    client.lost = True  # delivery succeeds on the first try
    runtime = _runtime(tmp_path, client, monkeypatch)
    runtime.conversation = SpendingConversation(tmp_path, writes=False)

    asyncio.run(runtime._run_continuation("carry on"))

    assert not (tmp_path / hce._PENDING_CONTINUATION).exists()
    last_files = client.sessions["futureagi-coordinator-state"][-1]["files"]
    assert hce._PENDING_CONTINUATION not in last_files

    fresh = tmp_path / "restarted"
    fresh.mkdir()
    client.events.clear()
    restarted = _runtime(fresh, client, monkeypatch)
    asyncio.run(restarted._restore_coordinator_state())
    assert restarted._read_pending_continuation() is None
    assert asyncio.run(restarted._replay_pending_continuation()) is False
    assert client.events == []


def test_carry_on_and_carry_on_designing_wire_lost_continuation_replay(
    tmp_path, monkeypatch
):
    from types import SimpleNamespace

    from fi.alk.harness import spend
    from fi.alk.harness.design import session as design_session
    from fi.alk.harness.design import workspace as design_workspace

    class MustNotRunConversation(EditingConversation):
        async def say(self, message, on_event=None):
            raise AssertionError("replayed continuation must not rerun model turn")

    # 1. Building-mode _carry_on -> _run_continuation wiring.
    build_dir = tmp_path / "build"
    build_dir.mkdir()
    monkeypatch.setattr(spend, "_stages", {})
    client = LosingClient(control_only=True)
    runtime = _runtime(build_dir, client, monkeypatch)
    runtime.conversation = SpendingConversation(build_dir, writes=False)
    monkeypatch.setattr(runtime, "_after_saved", lambda: None)

    with pytest.raises(ConversationTransportError):
        asyncio.run(runtime._carry_on())

    pending_id = runtime._read_pending_continuation()
    assert pending_id

    fresh = tmp_path / "build_restarted"
    fresh.mkdir()
    monkeypatch.setattr(spend, "_stages", {})
    client.events.clear()
    restarted = _runtime(fresh, client, monkeypatch)
    asyncio.run(restarted._restore_coordinator_state())
    restarted.conversation = MustNotRunConversation(fresh, writes=False)
    monkeypatch.setattr(restarted, "_build_is_over", lambda: True)
    assert asyncio.run(restarted._carry_on()) is True
    completed = [e["payload"] for e in client.events if e["kind"] == "turn_completed"]
    assert len(completed) == 1
    assert completed[0]["command_message_id"] == pending_id
    assert completed[0]["replayed"] is True

    # 2. Designing-mode _carry_on_designing -> _run_continuation wiring.
    design_dir = tmp_path / "design"
    design_dir.mkdir()
    monkeypatch.setattr(spend, "_stages", {})
    design_client = LosingClient(control_only=False)
    design_rt = _runtime(design_dir, design_client, monkeypatch)
    design_rt.job = {"metadata": {"design": {"name": "demo"}}}
    design_rt.design_tools = SimpleNamespace(reopen=False, done=False)
    design_rt.conversation = SpendingConversation(design_dir, writes=False)
    monkeypatch.setattr(
        design_workspace,
        "load_design",
        lambda _ws: SimpleNamespace(stage="contract"),
    )
    monkeypatch.setattr(design_session, "unfinished", lambda _stage: "keep designing")

    with pytest.raises(ConversationTransportError):
        asyncio.run(design_rt._carry_on_designing())

    design_pending = design_rt._read_pending_continuation()
    assert design_pending
    design_client.events.clear()
    design_restarted = _runtime(design_dir, design_client, monkeypatch)
    design_restarted.job = {"metadata": {"design": {"name": "demo"}}}
    design_restarted.conversation = MustNotRunConversation(design_dir, writes=False)
    assert asyncio.run(design_restarted._carry_on()) is True
    d_completed = [
        e["payload"] for e in design_client.events if e["kind"] == "turn_completed"
    ]
    assert len(d_completed) == 1
    assert d_completed[0]["command_message_id"] == design_pending
    assert d_completed[0]["replayed"] is True


def test_run_loop_replays_pending_continuation_before_polling_commands(
    tmp_path, monkeypatch
):
    from fi.alk.harness import hosted_chat_entrypoint as hce

    order: list[object] = []

    class OrderedLoopClient(LosingClient):
        def __init__(self) -> None:
            super().__init__(control_only=True)
            self.lost = True
            self._served = False

        async def emit(self, kind, **kwargs):
            if kind == "turn_completed":
                payload = kwargs.get("payload") or {}
                order.append(("turn_completed", payload.get("command_message_id")))
            return await super().emit(kind, **kwargs)

        async def commands(self):
            order.append("commands_polled")
            if not self._served:
                self._served = True
                return [
                    {
                        "sequence": 1,
                        "message_id": "queued-cmd-1",
                        "kind": "user_message",
                        "payload": {"content": "hello"},
                    }
                ]
            runtime.stopping.set()
            return []

    client = OrderedLoopClient()
    runtime = _runtime(tmp_path, client, monkeypatch)
    runtime.conversation = SpendingConversation(tmp_path, writes=False)
    monkeypatch.setattr(runtime, "_restore_provider_sessions", lambda: _noop_async())
    monkeypatch.setattr(runtime, "_restore_coordinator_state", lambda: _noop_async())

    async def _noop_async():
        return None

    async def _noop_activity():
        return None

    monkeypatch.setattr(runtime, "_pump_authoring_activity", _noop_activity)
    monkeypatch.setattr(runtime, "_build_is_over", lambda: True)

    # Seed a completed automatic continuation whose turn_completed was lost before restart.
    pending_id = "cont-lost-startup-1"
    runtime._write_dotfile(hce._PENDING_CONTINUATION, {"message_id": pending_id})
    runtime._write_journal({pending_id: "completed"})
    runtime._end_turn(pending_id, "success")

    asyncio.run(runtime._run_loop())

    assert ("turn_completed", pending_id) in order
    assert "commands_polled" in order
    assert order.index(("turn_completed", pending_id)) < order.index("commands_polled")


def test_land_on_turn_complete_skips_opening_health_and_sealed_bundle_checks(
    tmp_path, monkeypatch
):
    from test_nudge_turn import _suite

    root = _suite(tmp_path, "adds-a-big-mac")
    # Simulate an unsaved suite draft where environment-bundle/ lags behind scenarios/.
    bundle = root / "environment-bundle"
    (bundle / "scenarios").mkdir(parents=True)
    (bundle / "manifest.json").write_text("{}", encoding="utf-8")

    policy = tmp_path / "policy.yaml"
    policy.write_text(
        "schema_version: 1\nharness_chat:\n  enabled: true\n  stages:\n    builder:\n      enabled: true\n",
        encoding="utf-8",
    )
    client = BuilderClient()

    async def fake_overview() -> dict[str, Any]:
        return {}

    monkeypatch.setattr(client, "overview", fake_overview, raising=False)
    runtime = HostedChatRuntime(
        client=client,  # type: ignore[arg-type]
        policy=load_chat_policy(policy),
        workspace=root,
        source=tmp_path / "missing-source",
        job={"metadata": {"agent_name": "demo"}, "scenario_count": 1},
    )

    # Normal interactive chat still surfaces the sealed-bundle mismatch at open.
    normal_stage = asyncio.run(runtime._open_builder())
    assert any("out of step with the suite" in line for line in normal_stage.health_at_open)
    assert "Repair them first" in normal_stage.spec.system_prompt

    # Deferred-landing turns (evidence drafts / Epoch variations) never seal or publish
    # environment-bundle/, so opening health and bundle-drift checks must be skipped.
    runtime._land_on_turn_complete = True
    deferred_stage = asyncio.run(runtime._open_builder())
    assert deferred_stage.health_at_open == []
    assert "Repair them first" not in deferred_stage.spec.system_prompt
    assert "out of step with the suite" not in deferred_stage.spec.system_prompt

    check_tool = next(
        one for one in deferred_stage.spec.servers["suite"].tools if one.name == "check_health"
    )
    health_reply = asyncio.run(check_tool.handler({}))
    assert health_reply["content"][0]["text"].startswith("Healthy")

    # End-to-end through BuilderConversation.say: prompt arrives without a health-check prefix
    # and _last_health does not pollute the deferred-landing reply.
    seen_prompts: list[str] = []

    class FakeStage:
        def __init__(self, inner: Any) -> None:
            self.health_at_open = inner.health_at_open
            self.spec = SimpleNamespace(servers={})
            self.session_id = ""

        async def __aenter__(self) -> "FakeStage":
            return self

        async def __aexit__(self, *_exc: Any) -> None:
            return None

        async def say(self, message: str, on_event: Any = None) -> Any:
            seen_prompts.append(message)
            runtime._last_health = "stale warning from manual check"
            if on_event is not None:
                on_event(
                    RuntimeEvent(
                        kind="text",
                        text="Drafted evidence-case-1.",
                        detail={"stage": "builder"},
                    )
                )
            return SimpleNamespace(text="Drafted evidence-case-1.")

    monkeypatch.setattr(runtime, "_review_line", lambda: "Open rule review item")

    real_open = runtime._open_builder
    opened_sealed: list[list[str]] = []

    async def fake_open_builder(*, resume: bool = True) -> FakeStage:
        inner = await real_open(resume=resume)
        opened_sealed.append(list(inner.health_at_open))
        return FakeStage(inner)

    # Even if a warm BuilderConversation already opened an interactive stage (with stale bundle
    # health warnings), a deferred-landing turn closes and reopens cleanly with health skipped.
    runtime._land_on_turn_complete = False
    runtime.conversation = BuilderConversation(fake_open_builder)
    asyncio.run(runtime.conversation._opened())
    assert len(opened_sealed) == 1 and any(
        "out of step with the suite" in line for line in opened_sealed[0]
    )

    _turn(
        runtime,
        {
            "content": "Draft one scenario from /work/evidence.txt",
            "from_platform": True,
            "land_on_turn_complete": True,
        },
    )

    assert len(opened_sealed) == 2 and opened_sealed[1] == []
    assert seen_prompts == ["Draft one scenario from /work/evidence.txt"]
    assert _reply(client) == "Drafted evidence-case-1."
    assert "Still open from the last health check" not in _reply(client)
    assert "Open rule review item" not in _reply(client)


def test_land_on_turn_complete_replay_emits_checkpoint_committed_before_turn_completed(
    tmp_path, monkeypatch
):
    client = BuilderClient()
    runtime = _runtime(tmp_path, client, monkeypatch, closing=True)
    runtime._mint_published()
    runtime._write_journal({"m-1": "completed"})

    _turn(
        runtime,
        {
            "content": "Draft one scenario from /work/evidence.txt",
            "from_platform": True,
            "land_on_turn_complete": True,
        },
    )

    kinds = [e["kind"] for e in client.events]
    assert kinds[-2:] == ["checkpoint_committed", "turn_completed"]
    assert client.events[-1]["payload"]["replayed"] is True
