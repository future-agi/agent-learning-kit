"""Track C unit tests: media wire hardening (Opus N2) and Multimodal SDK (C-A2)."""

from __future__ import annotations

import asyncio
import base64
import json
import struct
import warnings
from collections.abc import Iterator, Mapping
from typing import Any

import numpy as np
import pytest

from fi.alk import trainer as sync_sdk
from fi.alk import trainer_async as async_sdk
from fi.alk.media import (
    AUDIO_DETAIL_KEY,
    MAX_MEDIA_BYTES,
    Media,
    MediaError,
    to_wire,
    validate_wire_blocks,
)
from fi.alk.trainer import (
    CORPUS_SYSTEM_PROMPT,
    Observation,
    TaskGroup,
    TrainerError,
)


def _make_wav_16k(*, fmt: int = 1, samples: int = 320) -> bytes:
    bits = 16 if fmt == 1 else 32
    block_align = bits // 8
    byte_rate = 16000 * block_align
    if fmt == 1:
        data = np.zeros(samples, dtype="<i2").tobytes()
    else:
        data = np.zeros(samples, dtype="<f4").tobytes()
    fmt_chunk = struct.pack("<4sIHHIIHH", b"fmt ", 16, fmt, 1, 16000, byte_rate, block_align, bits)
    data_chunk = struct.pack("<4sI", b"data", len(data)) + data
    riff_size = 4 + len(fmt_chunk) + len(data_chunk)
    return struct.pack("<4sI4s", b"RIFF", riff_size, b"WAVE") + fmt_chunk + data_chunk


# --- Opus N2: Media wire hardening -----------------------------------------------------------


def test_media_wire_refuses_unknown_blocks_with_data_and_bounds_others() -> None:
    b64_small = base64.b64encode(b"abcd").decode("ascii")

    # Raw {"type": "audio", "data": ...} MUST be refused (cannot slip past 6 MB cap or ORS spec).
    with pytest.raises(MediaError, match="unsupported block type"):
        validate_wire_blocks([{"type": "audio", "data": b64_small}])

    # Unknown block type carrying data MUST be refused.
    with pytest.raises(MediaError, match="unsupported block type"):
        validate_wire_blocks([{"type": "video", "data": b64_small}])

    # Unknown block type carrying detail.data MUST be refused.
    with pytest.raises(MediaError, match="unsupported block type"):
        validate_wire_blocks([{"type": "custom", "detail": {"data": b64_small}}])

    # Text block smuggling top-level data MUST be refused.
    with pytest.raises(MediaError, match="text block"):
        validate_wire_blocks([{"type": "text", "text": "hi", "data": b64_small}])

    # Unknown block type WITHOUT data is still size-bounded against max_media_bytes.
    huge_custom = {"type": "axtree", "payload": "A" * (MAX_MEDIA_BYTES + 100)}
    with pytest.raises(MediaError, match="MAX_MEDIA_BYTES"):
        validate_wire_blocks([huge_custom])

    # P2-C1: Text block detail payloads are also counted toward the 6 MB MAX_MEDIA_BYTES cap!
    huge_text_detail = {"type": "text", "text": "ok", "detail": {"blob": "Z" * (MAX_MEDIA_BYTES + 100)}}
    with pytest.raises(MediaError, match="MAX_MEDIA_BYTES"):
        validate_wire_blocks([huge_text_detail])

    half_text_detail = {"type": "text", "text": "ok", "detail": {"blob": "Z" * (MAX_MEDIA_BYTES // 2 + 100)}}
    with pytest.raises(MediaError, match="MAX_MEDIA_BYTES"):
        validate_wire_blocks([half_text_detail, half_text_detail])

    # Two medium custom blocks together exceeding cap are also refused.
    half_custom = {"type": "axtree", "payload": "B" * (MAX_MEDIA_BYTES // 2 + 100)}
    with pytest.raises(MediaError, match="MAX_MEDIA_BYTES"):
        validate_wire_blocks([half_custom, half_custom])

    # P1-12: Episode._parse_prompt / _parse_observation skips legacy URL-only image blocks
    # cleanly while still enforcing strict base64 validation when "data" is present.
    assert (
        sync_sdk.Episode._parse_prompt(
            [
                {"type": "text", "text": "Part A."},
                {"type": "image", "url": "https://example.com/legacy.png"},
                {"type": "text", "text": "Part B."},
            ]
        )
        == "Part A.\n\nPart B."
    )
    with pytest.raises(MediaError):
        sync_sdk.Episode._parse_prompt([{"type": "image", "data": ""}])

    # Valid text, image, and text+detail.futureagi_audio still pass cleanly.
    png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
    wav = _make_wav_16k(fmt=3)
    out = validate_wire_blocks(
        [
            Media(kind="image", mime_type="image/png", data=png),
            {"type": "text", "text": "Describe and transcribe."},
            Media(kind="audio", mime_type="audio/wav", data=wav, sample_rate=16000, num_frames=320),
        ]
    )
    assert len(out) == 3
    assert out[0]["type"] == "image"
    assert out[1]["type"] == "text" and out[1]["text"] == "Describe and transcribe."
    assert out[2]["type"] == "text" and AUDIO_DETAIL_KEY in out[2]["detail"]


# --- C-A2: Sync & Async Multimodal SDK -------------------------------------------------------


class _FakeTransport:
    def __init__(
        self,
        *,
        prompt_blocks: list[dict[str, Any]],
        terminal_arg: str | None = "answer",
        tool_result_blocks: list[dict[str, Any]] | None = None,
        split_too_large: bool = False,
    ) -> None:
        self.prompt_blocks = prompt_blocks
        self.terminal_arg = terminal_arg
        self.tool_result_blocks = tool_result_blocks or []
        self.split_too_large = split_too_large
        self.calls: list[dict[str, Any]] = []

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str],
        json_body: Any = None,
    ) -> tuple[int, Any]:
        del headers
        if url.endswith("/create"):
            return 200, {"sid": "s1"}
        if url.endswith(("/delete", "/delete_session")):
            return 200, {"ok": True}
        if url.endswith("/prompt"):
            return 200, list(self.prompt_blocks)
        if "/task_tools" in url:
            return 200, {
                "tools": [],
                "terminal_tool": {
                    "name": "submit_answer" if self.terminal_arg else "end_conversation",
                    "arg": self.terminal_arg,
                    "description": "End episode",
                },
                "speech_tool": None,
            }
        if url.endswith("/tasks"):
            if self.split_too_large:
                return 400, {
                    "detail": "split_too_large: split 'train' has 815226 tasks (max 10000); use /task_groups"
                }
            return 200, {"env_name": "fleurs", "tasks": ["t0", "t1"]}
        if url.endswith("/task_groups"):
            return 200, {
                "env_name": "fleurs",
                "split": (json_body or {}).get("split", "train"),
                "groups": [
                    {
                        "key": "kn_in.transcription",
                        "labels": {"language": "kn_in", "family": "transcription"},
                        "start": 0,
                        "count": 2282,
                    },
                    {
                        "key": "language_id",
                        "labels": {"family": "language_id"},
                        "start": 2282,
                        "count": 5000,
                    },
                ],
            }
        if url.endswith("/num_tasks"):
            return 200, {"env_name": "fleurs", "split": "train", "num_tasks": 7282}
        return 404, {"detail": f"unhandled {method} {url}"}

    def stream(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str],
        json_body: Any = None,
    ) -> Iterator[tuple[str, str]]:
        del method, headers
        if url.endswith("/create_session"):
            yield ("task_id", "s1")
            yield ("end", "")
            return
        if url.endswith("/call"):
            self.calls.append(dict(json_body or {}))
            name = (json_body or {}).get("name")
            if name in ("submit_answer", "end_conversation"):
                payload = {
                    "ok": True,
                    "output": {
                        "finished": True,
                        "reward": 1.0,
                        "blocks": [],
                        "metadata": {
                            "futureagi_grading": {
                                "graded": True,
                                "status": "passed",
                            }
                        },
                    },
                }
                yield ("end", json.dumps(payload))
                return
            payload = {
                "ok": True,
                "output": {
                    "finished": False,
                    "blocks": [
                        {"type": "text", "text": json.dumps({"heading_deg": 90.0})},
                        *self.tool_result_blocks,
                    ],
                },
            }
            yield ("end", json.dumps(payload))


class _FakeAsyncTransport:
    def __init__(self, inner: _FakeTransport) -> None:
        self._inner = inner

    async def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str],
        json_body: Any = None,
    ) -> tuple[int, Any]:
        return self._inner.request(method, url, headers=headers, json_body=json_body)

    async def stream(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str],
        json_body: Any = None,
    ):
        for ev in self._inner.stream(method, url, headers=headers, json_body=json_body):
            yield ev


def test_corpus_system_prompt_is_neutral() -> None:
    assert CORPUS_SYSTEM_PROMPT.strip()
    assert "customer" not in CORPUS_SYSTEM_PROMPT.lower()
    assert async_sdk.CORPUS_SYSTEM_PROMPT == CORPUS_SYSTEM_PROMPT


def test_sync_and_async_sdk_multimodal_observation_tool_media_finish_and_groups() -> None:
    png = b"\x89PNG\r\n\x1a\n" + b"\x01" * 24
    wav = _make_wav_16k(fmt=3, samples=320)
    aud_wire = to_wire(
        Media(kind="audio", mime_type="audio/wav", data=wav, sample_rate=16000, num_frames=320)
    )
    img_wire = to_wire(Media(kind="image", mime_type="image/png", data=png))
    prompt_blocks = [aud_wire, {"type": "text", "text": "Transcribe the clip."}, img_wire]

    # --- Sync Episode ---
    tr = _FakeTransport(
        prompt_blocks=prompt_blocks,
        terminal_arg="answer",
        tool_result_blocks=[img_wire],
        split_too_large=True,
    )
    sdk_kw = {"base_url": "http://local", "api_key": "k", "secret_key": "s", "transport": tr}

    with sync_sdk.episode("fleurs", split="train", index=0, keepalive_seconds=None, **sdk_kw) as ep:
        obs = ep.observation()
        assert isinstance(obs, Observation)
        assert len(obs.parts) == 3
        assert isinstance(obs.parts[0], Media) and obs.parts[0].kind == "audio"
        assert obs.parts[1] == "Transcribe the clip."
        assert isinstance(obs.parts[2], Media) and obs.parts[2].kind == "image"
        # Audio marker text is stripped; only real text remains in obs.text.
        assert obs.text == "Transcribe the clip."

        # prompt() warns ONCE naming observation() when media is present.
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            txt1 = ep.prompt()
            txt2 = ep.prompt()
        assert txt1 == "Transcribe the clip." and txt2 == "Transcribe the clip."
        assert len(caught) == 1
        assert "observation()" in str(caught[0].message)

        # ToolResult preserves both output and decoded media.
        res = ep.call("look", heading_deg=90.0)
        assert res.ok is True
        assert res.output == {"heading_deg": 90.0}
        assert len(res.media) == 1 and res.media[0].kind == "image" and res.media[0].data == png

        assert ep.terminal_arg == "answer"
        ep_res = ep.finish(answer="hello world")
        assert ep_res.graded and ep_res.reward == 1.0
        assert tr.calls[-1]["name"] == "submit_answer"
        assert tr.calls[-1]["input"] == {"answer": "hello world"}

    # finish() with no answer on terminal_arg env sends {terminal_arg: ""}.
    tr_empty = _FakeTransport(prompt_blocks=[{"type": "text", "text": "go"}], terminal_arg="answer")
    with sync_sdk.episode(
        "fleurs", split="train", index=0, keepalive_seconds=None, base_url="http://local", api_key="k", secret_key="s", transport=tr_empty
    ) as ep:
        ep.finish()
        assert tr_empty.calls[-1]["input"] == {"answer": ""}

    # finish(answer="x") on env with terminal_arg is None raises TrainerError.
    tr_no_arg = _FakeTransport(prompt_blocks=[{"type": "text", "text": "go"}], terminal_arg=None)
    with sync_sdk.episode(
        "retail", split="train", index=0, keepalive_seconds=None, base_url="http://local", api_key="k", secret_key="s", transport=tr_no_arg
    ) as ep:
        assert ep.terminal_arg is None
        with pytest.raises(TrainerError, match="no answer argument"):
            ep.finish(answer="unexpected")

    # tasks() on corpus 400 split_too_large names task_groups.
    with pytest.raises(TrainerError, match="task_groups") as exc_info:
        sync_sdk.tasks("fleurs", split="train", **sdk_kw)
    assert exc_info.value.code == "split_too_large"

    groups = sync_sdk.task_groups("fleurs", split="train", **sdk_kw)
    assert groups == [
        TaskGroup(
            key="kn_in.transcription",
            labels={"language": "kn_in", "family": "transcription"},
            start=0,
            count=2282,
        ),
        TaskGroup(key="language_id", labels={"family": "language_id"}, start=2282, count=5000),
    ]
    assert sync_sdk.num_tasks("fleurs", split="train", **sdk_kw) == 7282

    # --- Async Episode parity ---
    async def _run_async() -> None:
        inner = _FakeTransport(
            prompt_blocks=prompt_blocks,
            terminal_arg="answer",
            tool_result_blocks=[img_wire],
            split_too_large=True,
        )
        atr = _FakeAsyncTransport(inner)
        akw = {"base_url": "http://local", "api_key": "k", "secret_key": "s", "transport": atr}
        async with async_sdk.async_episode(
            "fleurs", split="train", index=0, keepalive_seconds=None, **akw
        ) as aep:
            aobs = await aep.observation()
            assert aobs == obs
            with warnings.catch_warnings(record=True) as acaught:
                warnings.simplefilter("always")
                t1 = await aep.prompt()
                t2 = await aep.prompt()
            assert t1 == "Transcribe the clip." and t2 == "Transcribe the clip."
            assert len(acaught) == 1 and "observation()" in str(acaught[0].message)

            ares = await aep.call("look", heading_deg=90.0)
            assert ares.output == {"heading_deg": 90.0}
            assert len(ares.media) == 1 and ares.media[0].data == png
            assert await aep.terminal_arg() == "answer"
            afin = await aep.finish(answer="async answer")
            assert afin.usable and afin.reward == 1.0
            assert inner.calls[-1]["input"] == {"answer": "async answer"}

        with pytest.raises(TrainerError, match="task_groups"):
            await async_sdk.async_tasks("fleurs", split="train", **akw)
        agroups = await async_sdk.async_task_groups("fleurs", split="train", **akw)
        assert agroups == groups
        assert await async_sdk.async_num_tasks("fleurs", split="train", **akw) == 7282

        # Async finish(answer="x") on terminal_arg=None raises TrainerError.
        inner_no = _FakeTransport(prompt_blocks=[{"type": "text", "text": "go"}], terminal_arg=None)
        async with async_sdk.async_episode(
            "retail", split="train", index=0, keepalive_seconds=None, base_url="http://local", api_key="k", secret_key="s", transport=_FakeAsyncTransport(inner_no)
        ) as aep_no:
            assert await aep_no.terminal_arg() is None
            with pytest.raises(TrainerError, match="no answer argument"):
                await aep_no.finish(answer="nope")

    asyncio.run(_run_async())
