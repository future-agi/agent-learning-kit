"""Tests for single-send voice recording delivery and inline audio size caps."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import wave
from pathlib import Path
from typing import Any

from fi.alk.harness import judge as judge_module


class _Goal:
    name = "confirm_action"
    description = "the agent confirms before acting"


class _World:
    def inspect(self) -> dict[str, Any]:
        return {"rows": []}

    def query(self, sql: str) -> list[dict[str, Any]]:
        return []


def _tool_call(name: str, args: dict[str, Any], idx: int = 1) -> dict[str, Any]:
    return {
        "id": f"call_{idx}",
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(args)},
    }


def _write_wav(path: Path, nframes: int, *, framerate: int = 8000) -> Path:
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(framerate)
        wf.writeframes(b"\x01\x02" * nframes)
    return path


def _has_audio(conversation: list[dict[str, Any]]) -> bool:
    return any(
        isinstance(m.get("content"), list)
        and any(
            isinstance(p, dict) and p.get("type") == "input_audio" for p in m["content"]
        )
        for m in conversation
    )


def test_recording_is_sent_once_and_stripped_on_subsequent_judge_steps(
    monkeypatch, tmp_path
):
    recording = _write_wav(tmp_path / "call.wav", nframes=100)
    seen_audio_per_turn: list[bool] = []
    seen_markers_per_turn: list[bool] = []

    turns = [
        {"role": "assistant", "tool_calls": [_tool_call("listen", {}, 1)]},
        {"role": "assistant", "tool_calls": [_tool_call("inspect_world", {}, 2)]},
        {"role": "assistant", "tool_calls": [_tool_call("inspect_world", {}, 3)]},
        {
            "role": "assistant",
            "tool_calls": [
                _tool_call(
                    "decide",
                    {
                        "verdict": "pass",
                        "evidence": "heard confirmation on recording",
                        "explanation": "agent confirmed the action",
                    },
                    4,
                )
            ],
        },
    ]

    def _complete(conversation, tools, forced):
        seen_audio_per_turn.append(_has_audio(conversation))
        seen_markers_per_turn.append(
            any(m.get("content") == judge_module._AUDIO_HEARD for m in conversation)
        )
        return turns[len(seen_audio_per_turn) - 1]

    monkeypatch.setattr(judge_module, "chat_completion", _complete)
    held, why = asyncio.run(
        judge_module.judge_sub_goal(_Goal(), _World(), [], recording=str(recording))
    )

    assert held is True
    assert "confirmed" in why
    # Turn 0: before listen -> no audio.
    # Turn 1: immediately after listen -> audio sent ONCE.
    # Turns 2 & 3: audio stripped and replaced with concise marker.
    assert seen_audio_per_turn == [False, True, False, False]
    assert seen_markers_per_turn == [False, False, True, True]


def test_final_verdict_does_not_reattach_audio_when_already_heard(
    monkeypatch, tmp_path
):
    recording = _write_wav(tmp_path / "call.wav", nframes=100)
    audio_sends = 0
    final_had_audio: list[bool] = []

    def _complete(conversation, tools, forced):
        nonlocal audio_sends
        has_audio = _has_audio(conversation)
        if has_audio:
            audio_sends += 1
        tool_names = [t.name for t in tools]
        if tool_names == ["decide"]:
            final_had_audio.append(has_audio)
            return {
                "role": "assistant",
                "tool_calls": [
                    _tool_call(
                        "decide",
                        {
                            "verdict": "pass",
                            "evidence": "recording already heard",
                            "explanation": "agent confirmed",
                        },
                        99,
                    )
                ],
            }
        if audio_sends == 0:
            return {"role": "assistant", "tool_calls": [_tool_call("listen", {}, 1)]}
        return {"role": "assistant", "tool_calls": [_tool_call("inspect_world", {}, 2)]}

    monkeypatch.setattr(judge_module, "chat_completion", _complete)
    held, _ = asyncio.run(
        judge_module.judge_sub_goal(_Goal(), _World(), [], recording=str(recording))
    )

    assert held is True
    assert audio_sends == 1
    assert final_had_audio == [False]


def test_oversized_wav_is_bounded_into_playable_wav_under_size_limit(
    monkeypatch, tmp_path
):
    recording = _write_wav(tmp_path / "large.wav", nframes=2000)  # > 4000 bytes
    monkeypatch.setenv("ALK_JUDGE_MAX_AUDIO_BYTES", "512")

    msg = judge_module._recording(str(recording))
    parts = msg["content"]
    assert "truncated" in parts[0]["text"].lower()
    raw = base64.b64decode(parts[1]["input_audio"]["data"])
    assert len(raw) <= 512
    with wave.open(io.BytesIO(raw), "rb") as wf:
        assert wf.getnchannels() == 1
        assert wf.getsampwidth() == 2
        assert wf.getnframes() > 0


def test_oversized_non_wav_falls_back_cleanly_to_transcript(monkeypatch, tmp_path):
    recording = tmp_path / "huge.mp3"
    recording.write_bytes(b"ID3" + b"\x00" * 2048)
    monkeypatch.setenv("ALK_JUDGE_MAX_AUDIO_BYTES", "256")
    seen_audio: list[bool] = []
    seen_unplayable: list[bool] = []

    turns = [
        {"role": "assistant", "tool_calls": [_tool_call("listen", {}, 1)]},
        {"role": "assistant", "tool_calls": [_tool_call("read_transcript", {}, 2)]},
        {
            "role": "assistant",
            "tool_calls": [
                _tool_call(
                    "decide",
                    {
                        "verdict": "pass",
                        "evidence": "transcript",
                        "explanation": "judged from transcript",
                    },
                    3,
                )
            ],
        },
    ]

    def _complete(conversation, tools, forced):
        seen_audio.append(_has_audio(conversation))
        seen_unplayable.append(
            any(m.get("content") == judge_module._UNPLAYABLE for m in conversation)
        )
        return turns[len(seen_audio) - 1]

    monkeypatch.setattr(judge_module, "chat_completion", _complete)
    held, why = asyncio.run(
        judge_module.judge_sub_goal(
            _Goal(),
            _World(),
            [],
            messages=[{"role": "assistant", "content": "confirmed"}],
            recording=str(recording),
        )
    )

    assert held is True
    assert "transcript" in why
    assert seen_audio == [False, False, False]
    assert seen_unplayable == [False, True, True]
