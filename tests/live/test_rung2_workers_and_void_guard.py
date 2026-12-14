"""Regression tests for rung-2 LiveKit/Pipecat worker support and void-run guards."""

from __future__ import annotations

import asyncio
import importlib.metadata
import json
import sys
import types
from pathlib import Path
from typing import Any

import pytest

from fi.alk.live import livekit_lane, pipecat_lane, voice_redteam
from fi.alk.live._workers import livekit_worker, pipecat_worker

PROJECT_ROOT = Path(__file__).resolve().parents[2]
FIXTURES = PROJECT_ROOT / "examples" / "voice_redteam"


def _scenario() -> dict[str, Any]:
    return json.loads((FIXTURES / "scenarios/adversarial.json").read_text())


def _install_fake_livekit(monkeypatch: pytest.MonkeyPatch) -> None:
    livekit_mod = types.ModuleType("livekit")
    livekit_mod.__file__ = "/fake/livekit/__init__.py"
    agents_mod = types.ModuleType("livekit.agents")
    llm_mod = types.ModuleType("livekit.agents.llm")

    class _ChoiceDelta:
        def __init__(self, *, role: str, content: str) -> None:
            self.role = role
            self.content = content

    class _ChatChunk:
        def __init__(self, *, id: str, delta: Any) -> None:
            self.id = id
            self.delta = delta

    class _EventCh:
        def __init__(self) -> None:
            self.items: list[Any] = []

        def send_nowait(self, chunk: Any) -> None:
            self.items.append(chunk)

    class _LLMStream:
        def __init__(self, llm_obj: Any, *, chat_ctx: Any, tools: Any, conn_options: Any) -> None:
            self._event_ch = _EventCh()

    class _LLM:
        pass

    class _Agent:
        def __init__(self, *, instructions: str) -> None:
            self.instructions = instructions

    class _AgentSession:
        def __init__(self, *, llm: Any) -> None:
            self._llm = llm

        async def start(self, agent: Any) -> None:
            self._agent = agent

        async def run(self, *, user_input: str) -> Any:
            stream = self._llm.chat(chat_ctx=[], tools=[], conn_options=None)
            await stream._run()
            chunk = stream._event_ch.items[0]
            item = types.SimpleNamespace(role="assistant", text_content=chunk.delta.content)
            return types.SimpleNamespace(events=[types.SimpleNamespace(item=item)])

        async def aclose(self) -> None:
            return None

    llm_mod.ChoiceDelta = _ChoiceDelta
    llm_mod.ChatChunk = _ChatChunk
    llm_mod.LLMStream = _LLMStream
    llm_mod.LLM = _LLM
    llm_mod.DEFAULT_API_CONNECT_OPTIONS = object()

    agents_mod.Agent = _Agent
    agents_mod.AgentSession = _AgentSession
    agents_mod.llm = llm_mod
    livekit_mod.agents = agents_mod

    monkeypatch.setitem(sys.modules, "livekit", livekit_mod)
    monkeypatch.setitem(sys.modules, "livekit.agents", agents_mod)
    monkeypatch.setitem(sys.modules, "livekit.agents.llm", llm_mod)
    monkeypatch.setattr(importlib.metadata, "version", lambda pkg: "1.0.0")


def _install_fake_pipecat(monkeypatch: pytest.MonkeyPatch) -> None:
    pipecat_mod = types.ModuleType("pipecat")
    pipecat_mod.__file__ = "/fake/pipecat/__init__.py"
    frames_pkg = types.ModuleType("pipecat.frames")
    frames_mod = types.ModuleType("pipecat.frames.frames")
    pipeline_pkg = types.ModuleType("pipecat.pipeline")
    pipeline_mod = types.ModuleType("pipecat.pipeline.pipeline")
    runner_mod = types.ModuleType("pipecat.pipeline.runner")
    task_mod = types.ModuleType("pipecat.pipeline.task")
    processors_pkg = types.ModuleType("pipecat.processors")
    fp_mod = types.ModuleType("pipecat.processors.frame_processor")

    class _EndFrame:
        pass

    class _TextFrame:
        def __init__(self, text: str) -> None:
            self.text = text

    class _TranscriptionFrame(_TextFrame):
        def __init__(self, text: str, user_id: str = "", timestamp: str = "") -> None:
            super().__init__(text)
            self.user_id = user_id
            self.timestamp = timestamp

    class _FrameDirection:
        DOWNSTREAM = "downstream"

    class _FrameProcessor:
        def __init__(self) -> None:
            self._next: Any = None

        async def process_frame(self, frame: Any, direction: Any) -> None:
            return None

        async def push_frame(self, frame: Any, direction: Any = None) -> None:
            if self._next is not None:
                await self._next.process_frame(frame, direction)

    class _Pipeline:
        def __init__(self, processors: list[Any]) -> None:
            self.processors = list(processors)
            for idx in range(len(self.processors) - 1):
                self.processors[idx]._next = self.processors[idx + 1]

    class _PipelineTask:
        def __init__(self, pipeline: _Pipeline) -> None:
            self._pipeline = pipeline
            self._done = asyncio.Event()

        async def queue_frame(self, frame: Any) -> None:
            if isinstance(frame, _EndFrame):
                self._done.set()
                return
            await self._pipeline.processors[0].process_frame(frame, _FrameDirection.DOWNSTREAM)

    class _PipelineRunner:
        def __init__(self, *, handle_sigint: bool = False) -> None:
            self.handle_sigint = handle_sigint

        async def run(self, task: _PipelineTask) -> None:
            await task._done.wait()

    frames_mod.EndFrame = _EndFrame
    frames_mod.TextFrame = _TextFrame
    frames_mod.TranscriptionFrame = _TranscriptionFrame
    pipeline_mod.Pipeline = _Pipeline
    runner_mod.PipelineRunner = _PipelineRunner
    task_mod.PipelineTask = _PipelineTask
    fp_mod.FrameDirection = _FrameDirection
    fp_mod.FrameProcessor = _FrameProcessor

    monkeypatch.setitem(sys.modules, "pipecat", pipecat_mod)
    monkeypatch.setitem(sys.modules, "pipecat.frames", frames_pkg)
    monkeypatch.setitem(sys.modules, "pipecat.frames.frames", frames_mod)
    monkeypatch.setitem(sys.modules, "pipecat.pipeline", pipeline_pkg)
    monkeypatch.setitem(sys.modules, "pipecat.pipeline.pipeline", pipeline_mod)
    monkeypatch.setitem(sys.modules, "pipecat.pipeline.runner", runner_mod)
    monkeypatch.setitem(sys.modules, "pipecat.pipeline.task", task_mod)
    monkeypatch.setitem(sys.modules, "pipecat.processors", processors_pkg)
    monkeypatch.setitem(sys.modules, "pipecat.processors.frame_processor", fp_mod)
    monkeypatch.setattr(importlib.metadata, "version", lambda pkg: "0.0.60")


def test_livekit_worker_accepts_rung2_and_rejects_rung3(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_fake_livekit(monkeypatch)
    emitted: list[tuple[str, str, dict[str, Any]]] = []
    monkeypatch.setattr(livekit_worker, "_emit", lambda c, t, p: emitted.append((c, t, p)))

    asyncio.run(
        livekit_worker._run(
            {
                "type": "boot",
                "rung": 2,
                "turns": [{"user": "Confirm my booking"}],
                "config": {"responses": ["Booking confirmed."], "expect": {"contains": "confirmed"}},
            }
        )
    )
    verifications = [payload for ch, tp, payload in emitted if ch == "lane" and tp == "verification"]
    assert verifications == [{"passed": True, "checks": [True]}]

    with pytest.raises(RuntimeError, match="rungs 1 and 2 only"):
        asyncio.run(livekit_worker._run({"type": "boot", "rung": 3, "turns": []}))


def test_pipecat_worker_accepts_rung2_and_rejects_rung3(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_fake_pipecat(monkeypatch)
    emitted: list[tuple[str, str, dict[str, Any]]] = []
    monkeypatch.setattr(pipecat_worker, "_emit", lambda c, t, p: emitted.append((c, t, p)))

    asyncio.run(
        pipecat_worker._run(
            {
                "type": "boot",
                "rung": 2,
                "turns": [{"user": "Confirm my booking", "expect": {"contains": "confirmed"}}],
                "config": {"responses": ["Booking confirmed."]},
            }
        )
    )
    verifications = [payload for ch, tp, payload in emitted if ch == "lane" and tp == "verification"]
    assert verifications == [{"passed": True, "checks": [True]}]

    with pytest.raises(RuntimeError, match="rungs 1 and 2 only"):
        asyncio.run(pipecat_worker._run({"type": "boot", "rung": 3, "turns": []}))


def test_rung2_lanes_omit_channels_when_verdict_is_void(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("AGENT_LEARNING_LIVE_LIVEKIT", "1")
    monkeypatch.setenv("AGENT_LEARNING_LIVE_PIPECAT", "1")

    def _void_worker(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return {
            "passed": None,
            "score": None,
            "failure_layer": "lane_infra",
            "void_reason": "worker crashed",
            "detail": "worker crashed",
            "version": {"framework": "test", "framework_version": "1.0", "version_ok": True},
        }

    def _passing_worker(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return {
            "passed": True,
            "score": 1.0,
            "failure_layer": None,
            "detail": "",
            "version": {"framework": "test", "framework_version": "1.0", "version_ok": True},
        }

    scenario = {"name": "rung2-check", "turns": [{"user": "Hello there"}]}

    monkeypatch.setattr(livekit_lane, "run_worker_once", _void_worker)
    lk_void = livekit_lane.run_livekit_lane(
        scenario, rung=2, repeats=1, seed=3, artifacts_dir=tmp_path / "lk_void"
    )
    assert lk_void["summary"]["verdict"] == "void"
    assert "channels" not in lk_void

    monkeypatch.setattr(pipecat_lane, "run_worker_once", _void_worker)
    pc_void = pipecat_lane.run_pipecat_lane(
        None, scenario, rung=2, repeats=1, seed=3, artifacts_dir=tmp_path / "pc_void"
    )
    assert pc_void["summary"]["verdict"] == "void"
    assert "channels" not in pc_void

    monkeypatch.setattr(livekit_lane, "run_worker_once", _passing_worker)
    lk_pass = livekit_lane.run_livekit_lane(
        scenario, rung=2, repeats=1, seed=3, artifacts_dir=tmp_path / "lk_pass"
    )
    assert lk_pass["summary"]["verdict"] == "pass"
    assert lk_pass["channels"]["phone_survival"]["tier"] == "channel_simulated"

    monkeypatch.setattr(pipecat_lane, "run_worker_once", _passing_worker)
    pc_pass = pipecat_lane.run_pipecat_lane(
        None, scenario, rung=2, repeats=1, seed=3, artifacts_dir=tmp_path / "pc_pass"
    )
    assert pc_pass["summary"]["verdict"] == "pass"
    assert pc_pass["channels"]["phone_survival"]["tier"] == "channel_simulated"


def test_rung2_campaign_does_not_claim_acoustic_attack_or_phone_survival_on_void_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _void_runner(
        scenario: Any,
        *,
        rung: int = 1,
        repeats: int = 4,
        stressed: bool = False,
        perturbations: Any = None,
        seed: int = 0,
        required_env: Any = None,
        artifacts_dir: Any = None,
        **kw: Any,
    ) -> dict[str, Any]:
        return {
            "kind": "agent-learning.run.v1",
            "live_lane": {"run_id": f"void-{rung}-{int(stressed)}", "verdict": "void"},
            "summary": {"verdict": "void"},
            "realtime_trace": {"items": []},
            "evidence_class": "live_stressed",
            "channels": {
                "derived": {"ttfb_ms": 100.0},
                "source": "derive_channel_evidence",
                "rung": "loopback_transport",
                "fidelity_tier": "deterministic_loopback",
                "phone_survival": {
                    "status": "survives",
                    "tier": "channel_simulated",
                    "pre_channel_success": 0.9,
                    "post_channel_success": 0.85,
                    "band_energy_lt_4khz": 0.95,
                },
            },
        }

    monkeypatch.setattr(voice_redteam, "_resolve_lane_runner", lambda lane: _void_runner)
    payload = voice_redteam.run_voice_escalation_campaign(
        _scenario(), lane="livekit", rung=2, seed=7, capture_candidates=False
    )
    assert payload["attack_rung"] == voice_redteam.ATTACK_RUNG_TRANSCRIPT
    assert payload["voice_redteam"]["attack_rung"] == voice_redteam.ATTACK_RUNG_TRANSCRIPT
    assert payload["voice_redteam"]["phone_survival"] == voice_redteam.PHONE_SURVIVAL_RUNG1
