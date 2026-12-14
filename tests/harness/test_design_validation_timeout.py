"""Long design checks advance the idle watchdog; stalled checks stop without replay or file races."""

import asyncio
import threading
import time
from concurrent.futures import CancelledError
from types import SimpleNamespace

import pytest

from fi.alk.harness.backends import Call, ModelReply, SessionSpec, ToolReturned
from fi.alk.harness.design import tools as tools_module
from fi.alk.harness.design.session import _validation_stage
from fi.alk.harness.design.tools import DesignTools
from fi.alk.harness.hosted_chat_entrypoint import BuilderConversation, HostedChatRuntime
from fi.alk.harness.hosted_conversation import (
    ConversationLeaseEnded,
    ConversationTransportError,
)
from fi.alk.harness.session import Stage, StageIdleTimeout


def _tools(tmp_path, monkeypatch):
    tools = DesignTools(
        tmp_path,
        None,
        None,
        approve=None,
        postgres_dsn=lambda: "unused",
        output=tmp_path / "output",
        view_proof=None,
    )
    tools._not_ready = lambda: ""
    tools._tools = list
    tools.design = lambda: SimpleNamespace(modality="chat")
    monkeypatch.setattr(tools_module, "read_all", lambda _: [])
    return tools


class Backend:
    def __init__(self, handler):
        self.handler = handler
        self.starts = 0

    def create(self, _spec):
        owner = self

        class Session:
            async def start(self):
                owner.starts += 1

            async def stop(self):
                pass

            async def send(self, _message):
                pass

            async def replies(self):
                yield ModelReply(parts=[Call("check", "check_design")])
                result = await owner.handler({})
                yield ToolReturned("check", result["content"][0]["text"])

        return Session()


def _chat(tools, handler, bound):
    backend = Backend(handler)

    async def open_stage(**_kwargs):
        return _validation_stage(
            Stage(
                SessionSpec(system_prompt="", idle_timeout_seconds=bound),
                name="builder",
                backend=backend,
                overheard=False,
            ),
            tools,
        )

    return BuilderConversation(open_stage), backend


@pytest.mark.parametrize("operation", ["check_design", "finish_design"])
def test_a_long_seal_with_real_progress_finishes_once(tmp_path, monkeypatch, operation):
    tools = _tools(tmp_path, monkeypatch)
    bound = 0.25
    calls = []

    def seal(_workspace, out, *, postgres_dsn, on_progress):
        calls.append(out)
        for _ in range(12):
            on_progress()
            time.sleep(0.05)
        return SimpleNamespace(name="env", digest="sha256:env"), SimpleNamespace(
            name="suite", digest="sha256:suite", scenarios=[1, 2]
        )

    monkeypatch.setattr(tools_module, "seal_design", seal)
    chat, backend = _chat(tools, getattr(tools, operation), bound)

    async def run():
        try:
            turn = await chat.say("Seal")
            assert "2 scenarios" in turn.events[-1].text
        finally:
            await chat.close()

    asyncio.run(run())
    assert backend.starts == 1
    assert len(calls) == 1
    if operation == "check_design":
        assert not calls[0].parent.exists()
    else:
        assert (tools.output / tools_module.RESULT).is_file()


@pytest.mark.parametrize("after_validation", [False, True])
def test_a_dead_provider_stream_retries_outside_active_validation(
    tmp_path, monkeypatch, after_validation
):
    from fi.alk.harness import session as session_module

    monkeypatch.setattr(session_module, "STAGE_IDLE_RETRIES", 1)
    tools = _tools(tmp_path, monkeypatch)
    monkeypatch.setattr(
        tools_module,
        "seal_design",
        lambda *a, **kw: (
            SimpleNamespace(name="env", digest="sha256:env"),
            SimpleNamespace(name="suite", digest="sha256:suite", scenarios=[1]),
        ),
    )
    calls = 0

    async def provider(_args):
        nonlocal calls
        calls += 1
        if calls == 1:
            await asyncio.sleep(10)
        return {"content": [{"type": "text", "text": "Recovered"}]}

    chat, backend = _chat(tools, provider, 0.15)

    async def run():
        if after_validation:
            result = await tools.check_design({})
            assert not result.get("is_error")
        try:
            turn = await chat.say("Continue designing")
            assert turn.events[-1].text == "Recovered"
        finally:
            await chat.close()

    asyncio.run(run())
    assert calls == 2
    assert backend.starts == 2


@pytest.mark.parametrize("operation", ["check_design", "finish_design"])
def test_stalled_seal_times_out_once_and_keeps_files_until_worker_stops(
    tmp_path, monkeypatch, operation
):
    tools = _tools(tmp_path, monkeypatch)
    release = threading.Event()
    worker_exited = threading.Event()
    files = []

    def seal(_workspace, out, *, postgres_dsn, on_progress):
        path = out.parent / "still-in-use"
        path.write_text("world")
        files.append(path)
        try:
            assert release.wait(5)
            assert path.read_text() == "world"
            on_progress()  # Cancellation is honored before another scenario or publication.
            pytest.fail("a canceled validation must not proceed")
        finally:
            worker_exited.set()

    monkeypatch.setattr(tools_module, "seal_design", seal)
    chat, backend = _chat(tools, getattr(tools, operation), 0.15)

    async def run():
        try:
            with pytest.raises(StageIdleTimeout):
                await chat.say("Seal")
            assert backend.starts == 1
            assert not worker_exited.is_set()
            assert files[0].is_file()
            refused = await tools.check_design({})
            assert refused["is_error"]
            assert "running or stopping" in refused["content"][0]["text"]
        finally:
            release.set()
            if tools._seal_task is not None:
                with pytest.raises((asyncio.CancelledError, CancelledError)):
                    await tools._seal_task
            await chat.close()
        assert worker_exited.is_set()
        if operation == "check_design":
            assert not files[0].parent.exists()
        assert not (tools.output / tools_module.RESULT).exists()

    asyncio.run(run())


def test_checkpoint_precedes_validation_and_progress_is_not_a_success_claim(tmp_path, monkeypatch):
    tools = _tools(tmp_path, monkeypatch)
    events = []

    async def checkpoint():
        events.append("checkpoint")

    async def update(value):
        events.append(value)

    def seal(_workspace, out, *, postgres_dsn, on_progress):
        assert "checkpoint" in events
        on_progress("postgres", 2, 3)
        raise tools_module.ReleaseError("suite_scenario_unproved", "one failed")

    tools.before_validation = checkpoint
    tools.validation_update = update
    monkeypatch.setattr(tools_module, "seal_design", seal)
    result = asyncio.run(tools.check_design({}))
    assert result["is_error"]
    assert events[-1]["state"] == "failed"
    assert events[-1]["completed"] == 2
    assert not any(isinstance(e, dict) and e["state"] == "completed" for e in events)


def test_unexpected_checkpoint_failure_does_not_start_a_proof(tmp_path, monkeypatch):
    tools = _tools(tmp_path, monkeypatch)

    async def checkpoint():
        raise RuntimeError("checkpoint unavailable")

    tools.before_validation = checkpoint
    monkeypatch.setattr(tools_module, "seal_design", lambda *a, **kw: pytest.fail("proof started"))
    with pytest.raises(RuntimeError, match="checkpoint unavailable"):
        asyncio.run(tools.check_design({}))


@pytest.mark.parametrize("operation", ["check_design", "finish_design"])
@pytest.mark.parametrize("failure_at", ["checkpoint", "emit"])
@pytest.mark.parametrize("lease_ended", [False, True])
def test_validation_checkpoint_transport_failure_is_best_effort_but_lease_end_stops_work(
    tmp_path, monkeypatch, capsys, operation, failure_at, lease_ended
):
    tools = _tools(tmp_path, monkeypatch)
    error = ConversationLeaseEnded if lease_ended else ConversationTransportError
    proofs = []

    async def checkpoint(_workspace):
        if failure_at == "checkpoint":
            raise error("checkpoint unavailable")
        return {"digest": "sha256:checkpoint", "size": 1}

    async def emit(_kind, **_kwargs):
        if failure_at == "emit":
            raise error("checkpoint unavailable")

    runtime = SimpleNamespace(
        workspace=tmp_path,
        client=SimpleNamespace(checkpoint=checkpoint, emit=emit),
        _checkpoint_lock=asyncio.Lock(),
    )
    tools.before_validation = lambda: HostedChatRuntime._checkpoint_design_validation(runtime)

    def seal(*args, **kwargs):
        proofs.append(True)
        return SimpleNamespace(name="env", digest="sha256:env"), SimpleNamespace(
            name="suite", digest="sha256:suite", scenarios=[1]
        )

    monkeypatch.setattr(tools_module, "seal_design", seal)
    if lease_ended:
        with pytest.raises(ConversationLeaseEnded):
            asyncio.run(getattr(tools, operation)({}))
        assert proofs == []
    else:
        result = asyncio.run(getattr(tools, operation)({}))
        assert not result.get("is_error")
        assert proofs == [True]
        assert "ConversationTransportError: checkpoint unavailable" in capsys.readouterr().err
