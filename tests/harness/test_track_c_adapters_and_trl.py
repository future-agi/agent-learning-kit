"""Track C unit tests: media_rows, TRL 1.19 audio/image log-prob fix, veRL, Tinker, and lazy dataset."""

from __future__ import annotations

import asyncio
import importlib
import io
import json
import struct
import sys
import tracemalloc
import types
from collections.abc import Mapping
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest
from PIL import Image

from fi.alk import trainer as sync_sdk
from fi.alk import trainer_async as async_sdk
from fi.alk.media import Media
from fi.alk.trainer import (
    CORPUS_SYSTEM_PROMPT,
    EpisodeResult,
    Observation,
    TaskGroup,
    ToolResult,
    TrainerError,
)
from fi.alk.trainer_adapters import trl as trl_adapter
from fi.alk.trainer_adapters._core import SessionGate
from fi.alk.trainer_adapters.corpus import (
    LazyCorpusDataset,
    block_order,
    corpus_dataset,
)
from fi.alk.trainer_adapters.media_rows import (
    SUPPORTED_PROCESSORS,
    MediaForward,
    RowMedia,
    check_processor_support,
    collate,
    render,
    verify_media_sensitivity,
)


def _png_bytes(color: tuple[int, int, int] = (200, 40, 20), size: tuple[int, int] = (16, 16)) -> bytes:
    img = Image.new("RGB", size, color=color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _wav_bytes(freq: float = 440.0, samples: int = 320) -> bytes:
    t = np.linspace(0.0, samples / 16000.0, samples, dtype=np.float32)
    pcm = np.round(0.3 * np.sin(2.0 * np.pi * freq * t) * 32767.0).astype("<i2").tobytes()
    fmt = struct.pack("<4sIHHIIHH", b"fmt ", 16, 1, 1, 16000, 32000, 2, 16)
    data = struct.pack("<4sI", b"data", len(pcm)) + pcm
    return struct.pack("<4sI4s", b"RIFF", 4 + len(fmt) + len(data), b"WAVE") + fmt + data


class Gemma4Processor:
    """Fake Gemma4Processor matching SUPPORTED_PROCESSORS for both image and audio."""

    image_token_id = 9001
    audio_token_id = 9002
    eos_token_id = 2
    pad_token_id = 0

    def apply_chat_template(
        self,
        conversation: list[dict[str, Any]],
        *,
        tools: Any = None,
        add_generation_prompt: bool = True,
        tokenize: bool = True,
        return_dict: bool = True,
        **_kw: Any,
    ) -> dict[str, Any]:
        del tools, add_generation_prompt, tokenize, return_dict
        ids: list[int] = [1]
        mm_type: list[int] = [0]
        pixel_list: list[np.ndarray] = []
        audio_feats: list[np.ndarray] = []
        audio_masks: list[np.ndarray] = []

        for msg in conversation:
            content = msg.get("content")
            if isinstance(content, list):
                for part in content:
                    ptype = part.get("type")
                    if ptype == "image":
                        ids.extend([self.image_token_id, self.image_token_id])
                        mm_type.extend([1, 1])
                        arr = np.asarray(part["image"], dtype=np.float32)
                        pixel_list.append(arr.mean(axis=(0, 1))[None, :])  # (1, 3)
                    elif ptype == "audio":
                        wf = np.asarray(part["audio"], dtype=np.float32)
                        # Feature length scales with waveform length (no raw waveform zero-padding!)
                        frames = max(2, len(wf) // 80)
                        ids.extend([self.audio_token_id] * 3)
                        mm_type.extend([2, 2, 2])
                        feat = np.full((1, frames, 4), float(np.abs(wf).mean() + 0.1), dtype=np.float32)
                        mask = np.ones((1, frames), dtype=np.bool_)
                        audio_feats.append(feat)
                        audio_masks.append(mask)
                    elif ptype == "text":
                        toks = [10 + (ord(c) % 50) for c in str(part.get("text") or "")[:4]]
                        ids.extend(toks or [11])
                        mm_type.extend([0] * len(toks or [11]))
            else:
                toks = [10 + (ord(c) % 50) for c in str(content or "")[:4]]
                ids.extend(toks or [11])
                mm_type.extend([0] * len(toks or [11]))

        out: dict[str, Any] = {
            "input_ids": [ids],
            "mm_token_type_ids": [mm_type],
        }
        if pixel_list:
            out["pixel_values"] = np.concatenate(pixel_list, axis=0)
        if audio_feats:
            out["input_features"] = audio_feats[0]
            out["input_features_mask"] = audio_masks[0]
        return out

    def decode(self, ids: list[int], skip_special_tokens: bool = True) -> str:
        del skip_special_tokens
        return f"decoded_{'_'.join(str(x) for x in ids)}"


class Qwen2_5_VLProcessor(Gemma4Processor):
    """Fake image-only processor matching SUPPORTED_PROCESSORS."""


class UnknownCustomProcessor(Gemma4Processor):
    """Unlisted processor that MUST be refused on first media row (guard G6)."""


# --- 1. media_rows.py: SUPPORTED_PROCESSORS, render, collate, MediaForward, G1/G3/G4/G5/G6 --


def test_media_rows_processor_table_collate_and_guards() -> None:
    assert "Gemma4Processor" in SUPPORTED_PROCESSORS
    assert "Qwen2_5_VLProcessor" in SUPPORTED_PROCESSORS
    assert "Qwen2_5OmniProcessor" in SUPPORTED_PROCESSORS

    # Guard G6: unlisted processor refused on first media row; image-only processor refused on audio.
    img_media = Media(kind="image", mime_type="image/png", data=_png_bytes())
    aud_media_short = Media(kind="audio", mime_type="audio/wav", data=_wav_bytes(samples=320), sample_rate=16000, num_frames=320)
    aud_media_long = Media(kind="audio", mime_type="audio/wav", data=_wav_bytes(samples=640), sample_rate=16000, num_frames=640)

    with pytest.raises(TrainerError, match="SUPPORTED_PROCESSORS"):
        check_processor_support(UnknownCustomProcessor(), {"image"})
    with pytest.raises(TrainerError, match="does not support media kind"):
        check_processor_support(Qwen2_5_VLProcessor(), {"audio"})
    check_processor_support(Gemma4Processor(), {"image", "audio"})

    proc = Gemma4Processor()
    ids0, row0 = render(proc, [{"role": "user", "content": [aud_media_short, "hi"]}])
    ids1, row1 = render(proc, [{"role": "user", "content": [aud_media_long, "hello"]}])
    assert row0.placeholders == 3 and row1.placeholders == 3
    assert row0.has_audio and row1.has_audio

    # Collate with left-padding + completion tokens:
    # row0 prompt len = len(ids0), left-padded by 2; completion len = 2 -> total seq = max_len + 4.
    seq_len = max(len(ids0), len(ids1)) + 4
    in_ids = np.zeros((2, seq_len), dtype=np.int64)
    attn = np.zeros((2, seq_len), dtype=np.int64)
    # Row 0: left-pad 2, prompt at [2 : 2+len(ids0)], completion at next 2
    in_ids[0, 2 : 2 + len(ids0)] = ids0
    in_ids[0, 2 + len(ids0) : 4 + len(ids0)] = [77, 78]
    attn[0, 2 : 4 + len(ids0)] = 1
    # Row 1: left-pad 0, prompt at [0 : len(ids1)], completion at next 2
    in_ids[1, : len(ids1)] = ids1
    in_ids[1, len(ids1) : len(ids1) + 2] = [79, 80]
    attn[1, : len(ids1) + 2] = 1

    collated = collate([row0, row1], in_ids, attn)
    # Per-token mm_token_type_ids aligned to first attended position, 0 on left-pad and completions!
    mm_t = collated["mm_token_type_ids"]
    assert mm_t[0, :2].tolist() == [0, 0]
    assert mm_t[0, 2 : 2 + len(ids0)].tolist() == row0.token_fields["mm_token_type_ids"]
    assert mm_t[0, 2 + len(ids0) :].tolist() == [0] * (seq_len - 2 - len(ids0))
    assert mm_t[1, : len(ids1)].tolist() == row1.token_fields["mm_token_type_ids"]
    assert mm_t[1, len(ids1) :].tolist() == [0] * (seq_len - len(ids1))

    # Audio features padded on mask-length axis (4 vs 8 frames) with mask=False on padded frames!
    assert collated["input_features"].shape == (2, 8, 4)
    assert collated["input_features_mask"].shape == (2, 8)
    assert collated["input_features_mask"][0, :4].all()
    assert not collated["input_features_mask"][0, 4:].any()
    assert collated["input_features_mask"][1, :8].all()

    # Image features concatenate cleanly along axis 0.
    i_ids0, i_row0 = render(proc, [{"role": "user", "content": [img_media, "see"]}])
    i_ids1, i_row1 = render(proc, [{"role": "user", "content": [img_media, "cat"]}])
    i_collated = collate(
        [i_row0, i_row1],
        np.array([i_ids0, i_ids1], dtype=np.int64),
        np.ones((2, len(i_ids0)), dtype=np.int64),
    )
    assert i_collated["pixel_values"].shape == (2, 3)

    # MediaForward guards G1 (placeholder mismatch), G3 (row cursor), G4 (digest tampering).
    class _SpyModel:
        def __init__(self) -> None:
            self.seen_kwargs: list[dict[str, Any]] = []

        def forward(self, input_ids: Any, attention_mask: Any = None, **kw: Any) -> Any:
            self.seen_kwargs.append({"input_ids": input_ids, "attention_mask": attention_mask, **kw})
            return np.zeros((input_ids.shape[0], input_ids.shape[1]), dtype=np.float32)

    spy = _SpyModel()
    # Chunked 1+1 pass consumes both rows cleanly.
    with MediaForward(spy, [row0, row1], placeholder_ids={9001, 9002}):
        spy.forward(in_ids[:1], attention_mask=attn[:1])
        spy.forward(in_ids[1:], attention_mask=attn[1:])
    assert len(spy.seen_kwargs) == 2
    assert "input_features" in spy.seen_kwargs[0] and "input_features" in spy.seen_kwargs[1]

    # G3: failing to consume all rows raises on exit.
    with (
        pytest.raises(TrainerError, match="guard G3"),
        MediaForward(spy, [row0, row1], placeholder_ids={9001, 9002}),
    ):
        spy.forward(in_ids[:1], attention_mask=attn[:1])

    # G1: corrupted input_ids missing a placeholder token raises!
    bad_ids = in_ids[:1].copy()
    bad_ids[bad_ids == 9002] = 11
    with (
        pytest.raises(TrainerError, match="guard G1"),
        MediaForward(spy, [row0], placeholder_ids={9001, 9002}),
    ):
        spy.forward(bad_ids, attention_mask=attn[:1])

    # G4: tampered feature tensor raises digest mismatch!
    tampered = RowMedia(
        media=list(row0.media),
        features=[{k: v.copy() for k, v in row0.features[0].items()}],
        token_fields=dict(row0.token_fields),
        placeholders=row0.placeholders,
        digest=row0.digest,
    )
    tampered.features[0]["input_features"][...] += 99.0
    with (
        pytest.raises(TrainerError, match="guard G4"),
        MediaForward(spy, [tampered], placeholder_ids={9001, 9002}),
    ):
        spy.forward(in_ids[:1], attention_mask=attn[:1])

    # G5: verify_media_sensitivity
    assert verify_media_sensitivity(-0.38, -6.22, has_audio=True) > 5.0
    with pytest.raises(TrainerError, match="guard G5"):
        verify_media_sensitivity(-2.0, -2.1, has_audio=True)
    assert verify_media_sensitivity(-1.0, -1.2, has_audio=False) == pytest.approx(0.2)
    with pytest.raises(TrainerError, match="guard G5"):
        verify_media_sensitivity(-1.0, -1.01, has_audio=False)


# --- 2. TRL 1.19 Audio & Image Log-Prob Regression Test + Guards G2/G6 + Tool Overflow -------


def test_trl_media_in_generation_old_ref_and_policy_logprobs(monkeypatch: pytest.MonkeyPatch) -> None:
    """Proves BOTH old/ref AND policy log-probs see image + audio features (and fail without overrides)."""
    SessionGate._reset_for_tests()
    trl_adapter._GRPO_TRAINER_CACHE.clear()

    aud0 = Media(kind="audio", mime_type="audio/wav", data=_wav_bytes(freq=220.0, samples=320), sample_rate=16000, num_frames=320)
    aud1 = Media(kind="audio", mime_type="audio/wav", data=_wav_bytes(freq=880.0, samples=480), sample_rate=16000, num_frames=480)
    img_tool = Media(kind="image", mime_type="image/png", data=_png_bytes((10, 200, 30)))

    submitted_answers: list[str | None] = []

    class _FakeEpisode:
        def __init__(self, idx: int) -> None:
            self._idx = idx
            self._terminal_arg = "answer"
            self._terminal_listed = True

        @property
        def terminal_tool(self) -> str:
            return "submit_answer"

        @property
        def terminal_arg(self) -> str:
            return "answer"

        def tools(self) -> list[dict[str, Any]]:
            return [{"name": "look", "description": "Look around", "input_schema": {"type": "object", "properties": {}}}]

        def _listing(self, format: str | None = None) -> dict[str, Any]:
            del format
            return {
                "tools": self.tools(),
                "terminal_tool": {"name": "submit_answer", "arg": "answer"},
                "speech_tool": None,
            }

        def observation(self) -> Observation:
            return Observation(parts=(aud0 if self._idx == 0 else aud1, f"Transcribe clip {self._idx}"))

        def prompt(self) -> str:
            return self.observation().text

        def _call(self, tool: str, arguments: Mapping[str, Any]) -> ToolResult:
            del arguments
            return ToolResult(tool=tool, ok=True, output={"ok": True}, media=(img_tool,))

        def finish(self, answer: str | None = None) -> EpisodeResult:
            submitted_answers.append(answer)
            return EpisodeResult(reward=1.0, graded=True, status="passed")

    @contextmanager
    def _fake_episode(env_name: str, **kw: Any):
        del env_name
        yield _FakeEpisode(int(kw.get("index", 0)))

    monkeypatch.setattr(sync_sdk, "episode", _fake_episode)

    Env = trl_adapter.environment_factory("fleurs_asr", split="train", max_concurrent_sessions=4)
    assert Env._terminal_arg == "answer"
    assert trl_adapter._default_system_prompt(Env) == CORPUS_SYSTEM_PROMPT

    # Minimal audio/image-sensitive linear model: audio encoder weight w_audio contributes to logits
    # ONLY when input_features is passed into model.forward!
    class _AudioSensitiveModel:
        def __init__(self) -> None:
            self.w_audio = np.ones((4,), dtype=np.float32)
            self.grad_audio = np.zeros((4,), dtype=np.float32)
            self.forward_calls: list[dict[str, Any]] = []

        def forward(self, input_ids: Any, attention_mask: Any = None, **kwargs: Any) -> np.ndarray:
            self.forward_calls.append({"has_audio": "input_features" in kwargs, "kwargs": kwargs})
            bsz, seq = input_ids.shape
            logits = np.zeros((bsz, seq), dtype=np.float32)
            if "input_features" in kwargs and kwargs["input_features"] is not None:
                feats = np.asarray(kwargs["input_features"], dtype=np.float32)
                mask = np.asarray(kwargs["input_features_mask"], dtype=np.float32)
                # Masked mean over frames -> (bsz, 4)
                masked = (feats * mask[:, :, None]).sum(axis=1) / np.maximum(mask.sum(axis=1, keepdims=True), 1.0)
                audio_score = masked @ self.w_audio  # (bsz,)
                logits += audio_score[:, None]
                self.grad_audio += masked.sum(axis=0)
            return logits

    # Fake TRL BaseGRPOTrainer modelling real TRL 1.19 rollout -> old/ref logps -> shuffle -> _compute_loss!
    class _FakeBaseGRPOTrainer:
        def __init__(self, *, model: Any, processing_class: Any, rollout_func: Any, reward_funcs: Any, **kw: Any) -> None:
            self.model = model
            self.ref_model = _AudioSensitiveModel()
            self.processing_class = processing_class
            self._tokenizer = processing_class
            self.rollout_func = rollout_func
            self.reward_funcs = reward_funcs
            self.chat_template = None
            self.chat_template_kwargs: dict[str, Any] = {}
            self.max_completion_length = kw.get("max_completion_length", 32)
            self.args = SimpleNamespace(use_vllm=kw.get("use_vllm", False), max_tool_calling_iterations=4)
            self.gen_calls: list[tuple[Any, Any]] = []
            self._fail_first_batch = kw.get("fail_first_batch", False)

        def _parse_response(self, tokenizer: Any, ids: list[int], prefix: list[int], tools: Any) -> dict[str, Any]:
            del tokenizer, prefix, tools
            if ids == [501]:
                return {"content": "", "tool_calls": [{"type": "function", "function": {"name": "look", "arguments": {}}}]}
            return {"content": "my final transcript", "tool_calls": []}

        def _generate_single_turn(
            self,
            prompt_ids_list: list[list[int]],
            images: Any,
            multimodal_fields: dict[str, Any],
            num_generations: int = 1,
        ) -> tuple[list[list[int]], list[list[float]], None]:
            del num_generations
            if self._fail_first_batch and len(prompt_ids_list) > 1:
                self._fail_first_batch = False
                raise RuntimeError("transient batch gen failure")
            self.gen_calls.append((images, dict(multimodal_fields)))
            return ([[55, 56] for _ in prompt_ids_list], [[-0.1, -0.2] for _ in prompt_ids_list], None)

        def _get_per_token_logps_and_entropies(self, model: Any, input_ids: Any, attention_mask: Any, *_a: Any, **_kw: Any) -> np.ndarray:
            return model.forward(input_ids=input_ids, attention_mask=attention_mask)

        def _generate_and_score_completions(self, inputs: list[dict[str, Any]]) -> dict[str, Any]:
            prompts = [row["prompt"] for row in inputs]
            out = self.rollout_func(prompts, self)
            # Build padded batch like TRL 1.19 does right after rollout_func returns
            seqs = [p + c for p, c in zip(out["prompt_ids"], out["completion_ids"], strict=True)]
            max_l = max(len(s) for s in seqs)
            ids_arr = np.zeros((len(seqs), max_l), dtype=np.int64)
            mask_arr = np.zeros((len(seqs), max_l), dtype=np.int64)
            for i, s in enumerate(seqs):
                ids_arr[i, max_l - len(s) :] = s
                mask_arr[i, max_l - len(s) :] = 1
            old_lp = self._get_per_token_logps_and_entropies(self.model, ids_arr, mask_arr)
            ref_lp = self._get_per_token_logps_and_entropies(self.ref_model, ids_arr, mask_arr)
            return {
                "input_ids": ids_arr,
                "attention_mask": mask_arr,
                "old_per_token_logps": old_lp,
                "ref_per_token_logps": ref_lp,
                "rewards": out["rewards"],
            }

        def _compute_loss(self, model: Any, inputs: dict[str, Any]) -> float:
            pol_lp = self._get_per_token_logps_and_entropies(
                model, inputs["input_ids"], inputs["attention_mask"]
            )
            return float(pol_lp.mean())

    fake_trl_mod = types.ModuleType("trl")
    fake_trl_mod.GRPOTrainer = _FakeBaseGRPOTrainer  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "trl", fake_trl_mod)

    GRPOTrainerCls = trl_adapter._get_grpo_trainer_class()
    model = _AudioSensitiveModel()
    trainer = GRPOTrainerCls(
        model=model,
        processing_class=Gemma4Processor(),
        environment_factory=Env,
        fail_first_batch=True,  # exercises per-prompt retry passing prompt's own media!
    )
    batch_inputs = [
        {"prompt": [{"role": "user", "content": ""}], "task_index": 0},
        {"prompt": [{"role": "user", "content": ""}], "task_index": 1},
    ]
    batch_out = trainer._generate_and_score_completions(batch_inputs)

    # 1. Per-prompt retry passed each prompt's own audio multimodal_fields!
    assert len(trainer.gen_calls) == 2
    assert "input_features" in trainer.gen_calls[0][1]
    assert "input_features" in trainer.gen_calls[1][1]
    assert trainer.gen_calls[0][1]["input_features"].shape[1] == 4  # 320 // 80
    assert trainer.gen_calls[1][1]["input_features"].shape[1] == 6  # 480 // 80

    # 2. Both old_per_token_logps and ref_per_token_logps saw audio features (non-zero!).
    assert float(batch_out["old_per_token_logps"].sum()) > 0.0
    assert float(batch_out["ref_per_token_logps"].sum()) > 0.0
    assert "alk_media" in batch_out and len(batch_out["alk_media"]) == 2
    assert submitted_answers == ["my final transcript", "my final transcript"]

    # 3. Permute rows (like TRL's shuffle_sequence_dict) and run _compute_loss -> policy sees audio & non-zero grad!
    model.grad_audio[...] = 0.0
    shuffled = {
        "input_ids": batch_out["input_ids"][::-1].copy(),
        "attention_mask": batch_out["attention_mask"][::-1].copy(),
        "alk_media": list(reversed(batch_out["alk_media"])),
    }
    loss_with = trainer._compute_loss(model, shuffled)
    assert loss_with > 0.0
    assert float(model.grad_audio.sum()) > 0.0

    # 4. Control proof: calling BaseGRPOTrainer._compute_loss directly (without overrides) yields EXACTLY ZERO grad!
    model.grad_audio[...] = 0.0
    loss_without = _FakeBaseGRPOTrainer._compute_loss(trainer, model, shuffled)
    assert loss_without == 0.0
    assert float(model.grad_audio.sum()) == 0.0

    # 5. Guard G6: audio + use_vllm=True MUST raise TrainerError!
    trainer_vllm = GRPOTrainerCls(
        model=_AudioSensitiveModel(),
        processing_class=Gemma4Processor(),
        environment_factory=Env,
        use_vllm=True,
    )
    with pytest.raises(TrainerError, match="use_vllm=True"):
        trainer_vllm._generate_and_score_completions(batch_inputs[:1])

    # 6. Guard G2: sampled placeholder token drops the rollout!
    trainer_g2 = GRPOTrainerCls(
        model=_AudioSensitiveModel(),
        processing_class=Gemma4Processor(),
        environment_factory=Env,
    )
    monkeypatch.setattr(
        trainer_g2,
        "_generate_single_turn",
        lambda p_ids, _imgs, _mm, num_generations=1: ([[9002, 55] for _ in p_ids], None, None),
    )
    g2_out = trainer_g2._generate_and_score_completions(batch_inputs[:1])
    assert g2_out["rewards"] == [None]

    # 7. Tool result media suffix overflow drops WHOLE suffix + its media (placeholder count unchanged!).
    trainer_ovf = GRPOTrainerCls(
        model=_AudioSensitiveModel(),
        processing_class=Gemma4Processor(),
        environment_factory=Env,
        max_completion_length=2,  # turn 1 emits [501] (len 1); tool suffix with image won't fit!
    )
    monkeypatch.setattr(
        trainer_ovf,
        "_generate_single_turn",
        lambda p_ids, _imgs, _mm, num_generations=1: ([[501] for _ in p_ids], None, None),
    )
    ovf_out = trainer_ovf._generate_and_score_completions(batch_inputs[:1])
    assert len(ovf_out["alk_media"]) == 1
    # Audio had 3 placeholders; image tool suffix (2 placeholders) was dropped whole so placeholders stays 3!
    assert ovf_out["alk_media"][0].placeholders == 3
    assert all(m.kind == "audio" for m in ovf_out["alk_media"][0].media)


# --- 3. veRL & Tinker Media Propagation (C-A4) -----------------------------------------------


def test_verl_and_tinker_media_propagation(monkeypatch: pytest.MonkeyPatch) -> None:
    SessionGate._reset_for_tests()
    img = Media(kind="image", mime_type="image/png", data=_png_bytes())
    aud = Media(kind="audio", mime_type="audio/wav", data=_wav_bytes(), sample_rate=16000, num_frames=320)

    # --- Stub veRL ---
    for pkg in ("verl", "verl.experimental", "verl.experimental.agent_loop", "verl.trainer", "verl.trainer.ppo"):
        monkeypatch.setitem(sys.modules, pkg, types.ModuleType(pkg))

    class _AgentLoopBase:
        def __init__(self, **kw: Any) -> None:
            self.__dict__.update(kw)

    class _Parser:
        async def extract_tool_calls(self, ids: list[int], tools: Any = None):
            del tools
            if 701 in ids:
                return "", [SimpleNamespace(name="look", arguments='{"heading_deg": 90}')]
            return "final answer", []

    agent_loop_mod = types.ModuleType("verl.experimental.agent_loop.agent_loop")
    agent_loop_mod.AgentLoopBase = _AgentLoopBase  # type: ignore[attr-defined]
    agent_loop_mod.AgentLoopMetrics = dict  # type: ignore[attr-defined]
    agent_loop_mod.AgentLoopOutput = lambda **kw: SimpleNamespace(**kw)  # type: ignore[attr-defined]
    agent_loop_mod.register = lambda _n: lambda cls: cls  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "verl.experimental.agent_loop.agent_loop", agent_loop_mod)

    tp_mod = types.ModuleType("verl.experimental.agent_loop.tool_parser")
    tp_mod.ToolParser = SimpleNamespace(get_tool_parser=lambda fmt, tok: _Parser())  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "verl.experimental.agent_loop.tool_parser", tp_mod)

    algos_mod = types.ModuleType("verl.trainer.ppo.core_algos")
    algos_mod.register_adv_est = lambda _n: lambda fn: fn  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "verl.trainer.ppo.core_algos", algos_mod)

    monkeypatch.delitem(sys.modules, "fi.alk.trainer_adapters.verl", raising=False)
    verl_mod = importlib.import_module("fi.alk.trainer_adapters.verl")

    verl_answers: list[str | None] = []

    class _FakeAsyncEp:
        def __init__(self, obs: Observation, tool_media: tuple[Media, ...] = ()) -> None:
            self._obs = obs
            self._tool_media = tool_media

        async def _listing(self, format: str | None = None) -> dict[str, Any]:
            del format
            return {
                "tools": [{"name": "look", "description": "look", "input_schema": {}}],
                "terminal_tool": {"name": "submit_answer", "arg": "answer"},
                "speech_tool": None,
            }

        async def terminal_arg(self) -> str:
            return "answer"

        async def observation(self) -> Observation:
            return self._obs

        async def prompt(self) -> str:
            return self._obs.text

        async def _call(self, name: str, args: Mapping[str, Any]) -> ToolResult:
            del args
            return ToolResult(tool=name, ok=True, output={"ok": True}, media=self._tool_media)

        async def finish(self, answer: str | None = None) -> EpisodeResult:
            verl_answers.append(answer)
            return EpisodeResult(reward=1.0, graded=True, status="passed")

    async def _run_verl_tests() -> None:
        from contextlib import asynccontextmanager

        current_ep = [_FakeAsyncEp(Observation(parts=(aud, "Transcribe.")), tool_media=(img,))]

        @asynccontextmanager
        async def _fake_async_episode(*_a: Any, **_kw: Any):
            yield current_ep[0]

        monkeypatch.setattr(async_sdk, "async_episode", _fake_async_episode)

        # 1. Missing processor on multimodal episode MUST raise TrainerError!
        gen_seen: list[dict[str, Any]] = []

        class _ServerMgr:
            def __init__(self, seqs: list[list[int]]) -> None:
                self._seqs = list(seqs)

            async def generate(self, **kw: Any):
                gen_seen.append(dict(kw))
                toks = self._seqs.pop(0)
                return SimpleNamespace(token_ids=toks, log_probs=[-0.1] * len(toks))

        async def _fake_apply(msgs: Any, **kw: Any) -> list[int]:
            del msgs
            return [10, 9001, 9001, 11] if (kw.get("images") or kw.get("audios")) else [10, 11]

        loop_no_proc = verl_mod.FutureAgiAgentLoop(
            config=SimpleNamespace(algorithm=SimpleNamespace(adv_estimator="fi_grpo")),
            rollout_config=SimpleNamespace(response_length=20, multi_turn=SimpleNamespace(format="hermes")),
            tokenizer=SimpleNamespace(eos_token_id=2),
            processor=None,
            turn_separator=[3],
            apply_chat_template=_fake_apply,
            server_manager=_ServerMgr([[50]]),
        )
        with pytest.raises(TrainerError, match="processor"):
            await loop_no_proc.run({}, extra_info={"fi_environment": "fleurs", "fi_index": 0})

        # 2. With processor: audio + tool image propagate to generate & AgentLoopOutput, answer passed to finish!
        loop_ok = verl_mod.FutureAgiAgentLoop(
            config=SimpleNamespace(algorithm=SimpleNamespace(adv_estimator="fi_grpo")),
            rollout_config=SimpleNamespace(response_length=20, multi_turn=SimpleNamespace(format="hermes")),
            tokenizer=SimpleNamespace(eos_token_id=2),
            processor=Gemma4Processor(),
            turn_separator=[3],
            apply_chat_template=_fake_apply,
            server_manager=_ServerMgr([[701], [702]]),
        )
        out = await loop_ok.run({}, extra_info={"fi_environment": "fleurs", "fi_index": 0})
        assert len(gen_seen) == 2
        assert "audio_data" in gen_seen[0] and len(gen_seen[0]["audio_data"]) == 1
        assert "image_data" in gen_seen[1] and len(gen_seen[1]["image_data"]) == 1
        assert "audio" in out.multi_modal_data and "image" in out.multi_modal_data
        assert verl_answers[-1] == "final answer"

        # 3. Overflow: tool suffix with media would exceed response_length -> stops BEFORE adding suffix or image!
        current_ep[0] = _FakeAsyncEp(Observation(parts=(aud, "Transcribe.")), tool_media=(img,))
        loop_tight = verl_mod.FutureAgiAgentLoop(
            config=SimpleNamespace(algorithm=SimpleNamespace(adv_estimator="fi_grpo")),
            rollout_config=SimpleNamespace(response_length=3, multi_turn=SimpleNamespace(format="hermes")),
            tokenizer=SimpleNamespace(eos_token_id=2),
            processor=Gemma4Processor(),
            turn_separator=[3],
            apply_chat_template=_fake_apply,
            server_manager=_ServerMgr([[701], [702]]),
        )
        out_tight = await loop_tight.run({}, extra_info={"fi_environment": "fleurs", "fi_index": 0})
        assert out_tight.response_ids == [701]
        assert "image" not in out_tight.multi_modal_data  # image suffix was never partially appended!

    asyncio.run(_run_verl_tests())

    # --- Stub Tinker ---
    for pkg in ("tinker_cookbook", "tinker_cookbook.rl"):
        monkeypatch.setitem(sys.modules, pkg, types.ModuleType(pkg))
    me_mod = types.ModuleType("tinker_cookbook.rl.message_env")
    me_mod.MessageEnv = object  # type: ignore[attr-defined]
    me_mod.EnvFromMessageEnv = lambda r, e: SimpleNamespace(renderer=r, message_env=e)  # type: ignore[attr-defined]
    me_mod.MessageStepResult = lambda **kw: SimpleNamespace(**kw)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "tinker_cookbook.rl.message_env", me_mod)
    ty_mod = types.ModuleType("tinker_cookbook.rl.types")
    ty_mod.EnvGroupBuilder = object  # type: ignore[attr-defined]
    ty_mod.PARSE_ERROR_MASKED_METRIC_KEY = "masked"  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "tinker_cookbook.rl.types", ty_mod)

    monkeypatch.delitem(sys.modules, "fi.alk.trainer_adapters.tinker", raising=False)
    tinker_mod = importlib.import_module("fi.alk.trainer_adapters.tinker")

    async def _run_tinker_tests() -> None:
        from contextlib import asynccontextmanager

        tinker_ep = [_FakeAsyncEp(Observation(parts=(aud, "Transcribe.")))]

        @asynccontextmanager
        async def _fake_async_episode(*_a: Any, **_kw: Any):
            yield tinker_ep[0]

        monkeypatch.setattr(async_sdk, "async_episode", _fake_async_episode)

        class _Renderer:
            def __init__(self, name: str, has_img: bool = True) -> None:
                self.name = name
                self._has_image_processor = has_img

            def create_conversation_prefix_with_tools(self, specs: Any, system_prompt: str = ""):
                del specs
                return [{"role": "system", "content": system_prompt}]

        gate = SessionGate(4)

        # Non-tml_v0 renderer refused for audio!
        bad_audio_env = tinker_mod.FutureAgiMessageEnv(
            "fleurs", _Renderer("qwen2_vl"), {"index": 0}, gate=gate
        )
        with pytest.raises(TrainerError, match="tml_v0"):
            await bad_audio_env.initial_observation()

        # tml_v0 renderer accepted for audio; submits plain-text answer!
        good_audio_env = tinker_mod.FutureAgiMessageEnv(
            "fleurs", _Renderer("tml_v0"), {"index": 0}, gate=gate
        )
        hist = await good_audio_env.initial_observation()
        assert hist[0]["content"] == CORPUS_SYSTEM_PROMPT
        assert isinstance(hist[1]["content"], list)
        assert hist[1]["content"][0]["type"] == "audio"
        step_res = await good_audio_env.step({"role": "assistant", "content": "tinker answer"})
        assert step_res.episode_done is True
        assert verl_answers[-1] == "tinker answer"

        # Renderer with _has_image_processor=False refused for images!
        tinker_ep[0] = _FakeAsyncEp(Observation(parts=(img, "Read text.")))
        bad_img_env = tinker_mod.FutureAgiMessageEnv(
            "ocr", _Renderer("text_only", has_img=False), {"index": 0}, gate=gate
        )
        with pytest.raises(TrainerError, match="_has_image_processor"):
            await bad_img_env.initial_observation()

        # group_builders with task_indices opens by split+index without calling async_tasks!
        builders = await tinker_mod.group_builders(
            "fleurs", _Renderer("tml_v0"), split="train", group_size=4, task_indices=[10, 20, 30]
        )
        assert [b.opening for b in builders] == [
            {"split": "train", "index": 10},
            {"split": "train", "index": 20},
            {"split": "train", "index": 30},
        ]

    asyncio.run(_run_tinker_tests())


# --- 4. C-A7: Lazy Block-Shuffled Dataset (4 ranks, determinism, 9M tasks < 50 MB) -----------


def test_lazy_corpus_dataset_4_ranks_determinism_filtering_and_9m_memory() -> None:
    groups = [
        TaskGroup(key="kn_in.ocr", labels={"language": "kn_in", "family": "ocr"}, start=0, count=600),
        TaskGroup(key="hi_in.ocr", labels={"language": "hi_in", "family": "ocr"}, start=600, count=400),
        TaskGroup(key="ta_in.ocr", labels={"language": "ta_in", "family": "ocr"}, start=1000, count=300),
    ]

    # 1. Every task visited EXACTLY ONCE per epoch across 4 ranks.
    all_seen: list[int] = []
    for r in range(4):
        all_seen.extend(block_order(groups, seed=42, epoch=0, block=64, rank=r, world_size=4))
    assert len(all_seen) == 1300
    assert sorted(all_seen) == list(range(1300))

    # 2. Same (seed, epoch) produces identical order; different epoch changes order.
    ord_a = list(block_order(groups, seed=42, epoch=0, block=64))
    ord_b = list(block_order(groups, seed=42, epoch=0, block=64))
    ord_e1 = list(block_order(groups, seed=42, epoch=1, block=64))
    assert ord_a == ord_b
    assert ord_a != ord_e1

    # 3. where + per_group filtering.
    filtered = list(
        block_order(groups, seed=1, epoch=0, block=32, where={"language": ["kn_in", "ta_in"]}, per_group=50)
    )
    assert len(filtered) == 100
    assert all((0 <= i < 50) or (1000 <= i < 1050) for i in filtered)

    # 4. corpus_dataset & LazyCorpusDataset yield TRL-compatible rows without materializing handles.
    ds = corpus_dataset("fleurs", groups=groups, seed=5, block=64, as_hf_iterable=False)
    assert isinstance(ds, LazyCorpusDataset)
    assert len(ds) == 1300
    first_row = next(iter(ds))
    assert first_row["prompt"] == [{"role": "user", "content": ""}]
    assert isinstance(first_row["task_index"], int)

    # 5. 9M-task synthetic corpus builds and iterates under 50 MB RAM!
    big_groups = [
        TaskGroup(key=f"g{i}", labels={"lang": f"l{i}"}, start=i * 300_000, count=300_000)
        for i in range(30)  # 9,000,000 tasks!
    ]
    tracemalloc.start()
    try:
        big_ds = LazyCorpusDataset(big_groups, seed=0, epoch=0, block=256)
        assert len(big_ds) == 9_000_000
        it = iter(big_ds)
        sample = [next(it)["task_index"] for _ in range(1000)]
        assert len(set(sample)) == 1000
        _cur, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 50 * 1024 * 1024, f"peak memory {peak / (1024 * 1024):.1f} MB exceeded 50 MB"


def test_media_forward_exercises_register_forward_pre_hook_with_kwargs() -> None:
    """Always-running test verifying MediaForward uses register_forward_pre_hook(with_kwargs=True)."""
    from fi.alk.trainer_adapters.media_rows import MediaForward, RowMedia

    class _HookHandle:
        def __init__(self, hooks: list[Any], fn: Any) -> None:
            self._hooks = hooks
            self._fn = fn
            self.removed = False

        def remove(self) -> None:
            self.removed = True
            if self._fn in self._hooks:
                self._hooks.remove(self._fn)

    class _HookableModel:
        def __init__(self) -> None:
            self._pre_hooks: list[Any] = []
            self.seen_kwargs: list[dict[str, Any]] = []

        def register_forward_pre_hook(self, hook: Any, *, with_kwargs: bool = False) -> _HookHandle:
            assert with_kwargs is True
            self._pre_hooks.append(hook)
            return _HookHandle(self._pre_hooks, hook)

        def __call__(self, *args: Any, **kwargs: Any) -> np.ndarray:
            for hook in list(self._pre_hooks):
                args, kwargs = hook(self, args, kwargs)
            self.seen_kwargs.append(dict(kwargs))
            return np.zeros((1, 4), dtype=np.float32)

    img = Media(kind="image", mime_type="image/png", data=_png_bytes())
    row = RowMedia(
        media=[img],
        features=[
            {
                "pixel_values": np.ones((1, 3, 4, 4), dtype=np.float32),
                "input_features": np.ones((1, 4, 4), dtype=np.float32),
            }
        ],
        placeholders=1,
    )
    model = _HookableModel()
    ids = np.array([[10, 9001, 20, 30]], dtype=np.int64)
    mask = np.ones_like(ids)
    with MediaForward(model, [row], placeholder_ids={9001}):
        assert len(model._pre_hooks) == 1
        model(input_ids=ids, attention_mask=mask)
    assert len(model._pre_hooks) == 0
    assert "pixel_values" in model.seen_kwargs[0]
    assert "input_features" in model.seen_kwargs[0]


def test_trl_119_real_trainer_multimodal_logprob_gradients(tmp_path: Path) -> None:
    """R2-P1-2 / R-15: real TRL GRPOTrainer + 2-layer causal LM proves old/ref/policy logps match with media and non-zero grads vs exact 0.0 stock."""
    torch = pytest.importorskip("torch")
    trl = pytest.importorskip("trl")
    transformers = pytest.importorskip("transformers")
    datasets = pytest.importorskip("datasets")

    from fi.alk.trainer_adapters.media_rows import RowMedia

    class _TinyMMConfig(transformers.PretrainedConfig):
        model_type = "tiny_alk_mm"

        def __init__(self, vocab_size: int = 32, hidden_size: int = 8, **kwargs: Any) -> None:
            super().__init__(**kwargs)
            self.vocab_size = vocab_size
            self.hidden_size = hidden_size
            self.pad_token_id = 0
            self.eos_token_id = 2

    class _TwoLayerMultimodalBackbone(torch.nn.Module):
        def __init__(self, config: _TinyMMConfig) -> None:
            super().__init__()
            self.embed = torch.nn.Embedding(config.vocab_size, config.hidden_size)
            self.layer1 = torch.nn.Linear(config.hidden_size, config.hidden_size)
            self.image_proj = torch.nn.Linear(4, config.hidden_size)
            self.audio_proj = torch.nn.Linear(4, config.hidden_size)

        def forward(
            self,
            input_ids: Any,
            attention_mask: Any = None,
            pixel_values: Any = None,
            input_features: Any = None,
            **_extra: Any,
        ) -> Any:
            del attention_mask
            h = torch.tanh(self.layer1(self.embed(input_ids)))
            if pixel_values is not None:
                img_feat = pixel_values.to(h.dtype).mean(dim=tuple(range(1, pixel_values.ndim - 1)))
                h = h + self.image_proj(img_feat).unsqueeze(1)
            if input_features is not None:
                aud_feat = input_features.to(h.dtype).mean(dim=tuple(range(1, input_features.ndim - 1)))
                h = h + self.audio_proj(aud_feat).unsqueeze(1)
            return transformers.modeling_outputs.BaseModelOutputWithPast(last_hidden_state=h)

    class _TwoLayerMultimodalLM(transformers.PreTrainedModel, transformers.GenerationMixin):
        config_class = _TinyMMConfig
        base_model_prefix = "model"

        def __init__(self, config: _TinyMMConfig) -> None:
            super().__init__(config)
            self.model = _TwoLayerMultimodalBackbone(config)
            self.lm_head = torch.nn.Linear(config.hidden_size, config.vocab_size)
            self.generation_config = transformers.GenerationConfig.from_model_config(config)
            self.post_init()

        @property
        def image_proj(self) -> Any:
            return self.model.image_proj

        @property
        def audio_proj(self) -> Any:
            return self.model.audio_proj

        def get_input_embeddings(self) -> Any:
            return self.model.embed

        def get_output_embeddings(self) -> Any:
            return self.lm_head

        def forward(
            self,
            input_ids: Any,
            attention_mask: Any = None,
            pixel_values: Any = None,
            input_features: Any = None,
            logits_to_keep: int = 0,
            **_extra: Any,
        ) -> Any:
            out = self.model(
                input_ids=input_ids,
                attention_mask=attention_mask,
                pixel_values=pixel_values,
                input_features=input_features,
            )
            logits = self.lm_head(out.last_hidden_state)
            if isinstance(logits_to_keep, int) and logits_to_keep > 0:
                logits = logits[:, -logits_to_keep:, :]
            return transformers.modeling_outputs.CausalLMOutputWithPast(logits=logits)

    class _TinyTokenizer(transformers.PreTrainedTokenizer):
        def __init__(self) -> None:
            self._vocab = {f"t{i}": i for i in range(32)}
            self._vocab["<pad>"] = 0
            self._vocab["<bos>"] = 1
            self._vocab["<eos>"] = 2
            self._vocab["<image>"] = 29
            self._vocab["<audio>"] = 30
            self._id_to_tok = {v: k for k, v in self._vocab.items()}
            super().__init__(pad_token="<pad>", bos_token="<bos>", eos_token="<eos>")
            self.image_token_id = 29
            self.audio_token_id = 30

        @property
        def vocab_size(self) -> int:
            return len(self._vocab)

        def get_vocab(self) -> dict[str, int]:
            return dict(self._vocab)

        def _tokenize(self, text: str, **_kw: Any) -> list[str]:
            return text.split() or ["<bos>"]

        def _convert_token_to_id(self, token: str) -> int:
            return self._vocab.get(token, 3)

        def _convert_id_to_token(self, index: int) -> str:
            return self._id_to_tok.get(index, "t3")

        def save_vocabulary(self, save_directory: str, filename_prefix: str | None = None) -> tuple[str]:
            out = Path(save_directory) / f"{filename_prefix or ''}vocab.json"
            out.write_text(json.dumps(self._vocab), encoding="utf-8")
            return (str(out),)

    torch.manual_seed(0)
    cfg = _TinyMMConfig(vocab_size=32, hidden_size=8)
    model = _TwoLayerMultimodalLM(cfg)
    tok = _TinyTokenizer()
    train_ds = datasets.Dataset.from_list([{"prompt": "t1 t2"}, {"prompt": "t3 t4"}])

    import copy

    grpo_args = trl.GRPOConfig(
        output_dir=str(tmp_path / "trl_out"),
        use_cpu=True,
        report_to="none",
        per_device_train_batch_size=2,
        num_generations=2,
        max_completion_length=4,
        beta=0.0,
        num_iterations=2,
        remove_unused_columns=False,
        bf16=False,
        fp16=False,
    )

    GRPOTrainerCls = trl_adapter._get_grpo_trainer_class()
    assert issubclass(GRPOTrainerCls, trl.GRPOTrainer)
    trainer = GRPOTrainerCls(
        model=model,
        reward_funcs=[lambda completions, **kw: [1.0] * len(completions)],
        args=grpo_args,
        train_dataset=train_ds,
        processing_class=tok,
    )
    trainer.ref_model = copy.deepcopy(trainer.model).eval()
    trainer.beta = 0.1
    trainer.current_gradient_accumulation_steps = 1

    img = Media(kind="image", mime_type="image/png", data=_png_bytes())
    aud = Media(kind="audio", mime_type="audio/wav", data=_wav_bytes(), sample_rate=16000, num_frames=320)
    rows = [
        RowMedia(
            media=[img, aud],
            features=[
                {
                    "pixel_values": torch.full((1, 2, 4), 1.5, dtype=torch.float32),
                    "input_features": torch.full((1, 3, 4), 0.75, dtype=torch.float32),
                }
            ],
            placeholders=2,
        ),
        RowMedia(
            media=[img, aud],
            features=[
                {
                    "pixel_values": torch.full((1, 2, 4), -0.5, dtype=torch.float32),
                    "input_features": torch.full((1, 3, 4), 1.25, dtype=torch.float32),
                }
            ],
            placeholders=2,
        ),
    ]

    prompt_ids = torch.tensor([[1, 29, 30, 4], [1, 29, 30, 5]], dtype=torch.long)
    prompt_mask = torch.ones_like(prompt_ids)
    completion_ids = torch.tensor([[6, 7, 8], [9, 10, 11]], dtype=torch.long)
    completion_mask = torch.ones_like(completion_ids)
    input_ids = torch.cat([prompt_ids, completion_ids], dim=1)
    attention_mask = torch.cat([prompt_mask, completion_mask], dim=1)
    logits_to_keep = completion_ids.size(1)

    # 1. Real GRPOTrainer._get_per_token_logps_and_entropies for old, ref, and policy with media attached
    trainer._alk_placeholder_ids = frozenset({29, 30})
    trainer._alk_logp_media = rows
    with torch.no_grad():
        old_logps, _, _ = trainer._get_per_token_logps_and_entropies(
            trainer.model, input_ids, attention_mask, logits_to_keep
        )
        ref_logps, _, _ = trainer._get_per_token_logps_and_entropies(
            trainer.ref_model, input_ids, attention_mask, logits_to_keep
        )
    policy_logps, _, _ = trainer._get_per_token_logps_and_entropies(
        trainer.model, input_ids, attention_mask, logits_to_keep
    )
    assert torch.allclose(old_logps, ref_logps, atol=1e-6)
    assert torch.allclose(old_logps, policy_logps, atol=1e-6)

    # 2. Real GRPOTrainer._compute_loss re-binds inputs["alk_media"] and yields strictly > 0 multimodal grads!
    trainer._alk_logp_media = None
    trainer.model.zero_grad(set_to_none=True)
    batch_inputs = {
        "prompt_ids": prompt_ids,
        "prompt_mask": prompt_mask,
        "completion_ids": completion_ids,
        "completion_mask": completion_mask,
        "advantages": torch.tensor([1.0, -0.5], dtype=torch.float32),
        "old_per_token_logps": old_logps.detach(),
        "ref_per_token_logps": ref_logps.detach(),
        "num_items_in_batch": completion_mask.sum(),
        "alk_media": rows,
    }
    loss = trainer._compute_loss(trainer.model, batch_inputs)
    loss.backward()
    img_grad_norm = float(trainer.model.image_proj.weight.grad.norm()) if trainer.model.image_proj.weight.grad is not None else 0.0
    aud_grad_norm = float(trainer.model.audio_proj.weight.grad.norm()) if trainer.model.audio_proj.weight.grad is not None else 0.0
    assert img_grad_norm > 0.0, f"expected non-zero image_proj grad norm, got {img_grad_norm}"
    assert aud_grad_norm > 0.0, f"expected non-zero audio_proj grad norm, got {aud_grad_norm}"

    # 3. Control: calling stock trl.GRPOTrainer._get_per_token_logps_and_entropies (overrides removed!)
    # drops media -> log-probs differ AND image_proj & audio_proj receive EXACT ZERO gradient (0.0)!
    trainer.model.zero_grad(set_to_none=True)
    trainer._alk_logp_media = rows
    stock_logps, _, _ = trl.GRPOTrainer._get_per_token_logps_and_entropies(
        trainer, trainer.model, input_ids, attention_mask, logits_to_keep
    )
    assert not torch.allclose(stock_logps, policy_logps.detach(), atol=1e-5)
    (-stock_logps.mean()).backward()
    stock_img_grad = 0.0 if trainer.model.image_proj.weight.grad is None else float(trainer.model.image_proj.weight.grad.abs().sum())
    stock_aud_grad = 0.0 if trainer.model.audio_proj.weight.grad is None else float(trainer.model.audio_proj.weight.grad.abs().sum())
    assert stock_img_grad == 0.0
    assert stock_aud_grad == 0.0
