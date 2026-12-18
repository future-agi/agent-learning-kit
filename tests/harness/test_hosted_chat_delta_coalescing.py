"""Unit tests for assistant_delta coalescing in HostedChatRuntime._pump_events."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

from fi.alk.harness import hosted_chat_entrypoint as hce
from fi.alk.harness.session import TEXT, TOOL, Event


def _make_runtime(
    tmp_path: Path,
    *,
    flush_window: float = 0.25,
    max_bytes: int = 2048,
) -> tuple[hce.HostedChatRuntime, list[tuple[str, dict[str, Any]]]]:
    emitted: list[tuple[str, dict[str, Any]]] = []

    class FakeClient:
        def __init__(self) -> None:
            self.turn_context: dict[str, Any] = {}

        async def emit(self, kind: str, **kwargs: Any) -> dict[str, Any]:
            emitted.append((kind, kwargs))
            return {"accepted": True}

    runtime = object.__new__(hce.HostedChatRuntime)
    runtime.workspace = tmp_path / "workspace"
    runtime.workspace.mkdir(parents=True, exist_ok=True)
    runtime.client = FakeClient()  # type: ignore[assignment]
    runtime.conversation = SimpleNamespace(stage_name="build")  # type: ignore[assignment]
    runtime._offered_tools = MagicMock(return_value=None)  # type: ignore[method-assign]
    runtime._unoffered_calls = set()
    runtime._tool_names = {}
    runtime._nudge = None
    runtime._nudge_dirty = False
    runtime._last_health = ""
    runtime._terminal_turn_failure = None
    runtime._checkpoint_lock = asyncio.Lock()
    runtime._delta_flush_window_seconds = flush_window
    runtime._delta_flush_max_bytes = max_bytes
    return runtime, emitted


def test_pump_events_coalesces_twenty_rapid_chunks_into_single_delta_post(
    tmp_path: Path,
) -> None:
    runtime, emitted = _make_runtime(tmp_path, flush_window=1.0, max_bytes=2048)
    words = [f"word{i} " for i in range(20)]

    async def _run() -> None:
        queue: asyncio.Queue[Event | None] = asyncio.Queue()
        for word in words:
            queue.put_nowait(
                Event(kind=TEXT, text=word, detail={"stage": "build", "partial": True})
            )
        queue.put_nowait(None)
        emitted_text: list[str] = []
        turn_failures: list[str] = []
        await runtime._pump_events(
            queue,
            assistant_message_id="msg-1",
            fallback_invocation_id="inv-1",
            emitted_text=emitted_text,
            turn_failures=turn_failures,
        )

    asyncio.run(_run())

    delta_events = [kw for kind, kw in emitted if kind == "assistant_delta"]
    assert len(delta_events) == 1
    assert delta_events[0]["message_id"] == "msg-1"
    assert delta_events[0]["payload"]["text"] == "".join(words)


def test_pump_events_flushes_deltas_when_byte_cap_is_reached(tmp_path: Path) -> None:
    runtime, emitted = _make_runtime(tmp_path, flush_window=5.0, max_bytes=2048)
    chunk = "a" * 600 + " "
    chunks = [chunk for _ in range(5)]  # ~3005 bytes total -> crosses 2048 cap

    async def _run() -> None:
        queue: asyncio.Queue[Event | None] = asyncio.Queue()
        for piece in chunks:
            queue.put_nowait(
                Event(kind=TEXT, text=piece, detail={"stage": "build", "partial": True})
            )
        queue.put_nowait(None)
        await runtime._pump_events(
            queue,
            assistant_message_id="msg-bytes",
            fallback_invocation_id="inv-bytes",
            emitted_text=[],
            turn_failures=[],
        )

    asyncio.run(_run())

    delta_texts = [
        kw["payload"]["text"] for kind, kw in emitted if kind == "assistant_delta"
    ]
    assert len(delta_texts) == 2
    assert len(delta_texts[0].encode("utf-8")) >= 2048
    assert "".join(delta_texts) == "".join(chunks)


def test_pump_events_flushes_deltas_after_time_window_elapses(tmp_path: Path) -> None:
    runtime, emitted = _make_runtime(tmp_path, flush_window=0.05, max_bytes=2048)

    async def _run() -> None:
        queue: asyncio.Queue[Event | None] = asyncio.Queue()
        task = asyncio.create_task(
            runtime._pump_events(
                queue,
                assistant_message_id="msg-time",
                fallback_invocation_id="inv-time",
                emitted_text=[],
                turn_failures=[],
            )
        )
        queue.put_nowait(
            Event(kind=TEXT, text="first ", detail={"stage": "build", "partial": True})
        )
        queue.put_nowait(
            Event(kind=TEXT, text="part ", detail={"stage": "build", "partial": True})
        )
        await asyncio.sleep(0.15)
        assert [
            kw["payload"]["text"] for kind, kw in emitted if kind == "assistant_delta"
        ] == ["first part "]
        queue.put_nowait(
            Event(
                kind=TEXT,
                text="second part",
                detail={"stage": "build", "partial": True},
            )
        )
        queue.put_nowait(None)
        await task

    asyncio.run(_run())

    delta_texts = [
        kw["payload"]["text"] for kind, kw in emitted if kind == "assistant_delta"
    ]
    assert delta_texts == ["first part ", "second part"]


def test_pump_events_flushes_pending_deltas_before_non_delta_events(
    tmp_path: Path,
) -> None:
    runtime, emitted = _make_runtime(tmp_path, flush_window=5.0, max_bytes=2048)

    async def _run() -> None:
        queue: asyncio.Queue[Event | None] = asyncio.Queue()
        queue.put_nowait(
            Event(
                kind=TEXT, text="Checking ", detail={"stage": "build", "partial": True}
            )
        )
        queue.put_nowait(
            Event(kind=TEXT, text="now. ", detail={"stage": "build", "partial": True})
        )
        queue.put_nowait(
            Event(
                kind=TOOL,
                tool="read_file",
                detail={"stage": "build", "call_id": "call-1", "label": "Read"},
            )
        )
        queue.put_nowait(
            Event(kind=TEXT, text="Done.", detail={"stage": "build", "partial": True})
        )
        queue.put_nowait(None)
        await runtime._pump_events(
            queue,
            assistant_message_id="msg-order",
            fallback_invocation_id="inv-order",
            emitted_text=[],
            turn_failures=[],
        )

    asyncio.run(_run())

    kinds = [kind for kind, _ in emitted]
    assert kinds == ["assistant_delta", "tool_started", "assistant_delta"]
    assert emitted[0][1]["payload"]["text"] == "Checking now. "
    assert emitted[2][1]["payload"]["text"] == "Done."


def test_pump_events_coalescing_preserves_secret_redaction(tmp_path: Path) -> None:
    assert hasattr(hce._DeltaCleaner, "_shed")
    cleaner = hce._DeltaCleaner()
    long_text = "x" * (hce._HOLD_SOFT + 64)
    assert cleaner.feed(long_text) + cleaner.flush() == long_text
    runtime, emitted = _make_runtime(tmp_path, flush_window=1.0, max_bytes=2048)
    raw_secret = "sk-proj-" + ("A1b2C3d4E5f6" * 4)

    async def _run() -> None:
        queue: asyncio.Queue[Event | None] = asyncio.Queue()
        for piece in (
            "Token is ",
            "sk-proj-",
            "A1b2C3d4E5f6" * 2,
            "A1b2C3d4E5f6" * 2,
            " ok.",
        ):
            queue.put_nowait(
                Event(kind=TEXT, text=piece, detail={"stage": "build", "partial": True})
            )
        queue.put_nowait(None)
        await runtime._pump_events(
            queue,
            assistant_message_id="msg-secret",
            fallback_invocation_id="inv-secret",
            emitted_text=[],
            turn_failures=[],
        )

    asyncio.run(_run())

    delta_texts = [
        kw["payload"]["text"] for kind, kw in emitted if kind == "assistant_delta"
    ]
    combined = "".join(delta_texts)
    assert len(delta_texts) == 1
    assert raw_secret not in combined
    assert "Token is " in combined
    assert " ok." in combined
