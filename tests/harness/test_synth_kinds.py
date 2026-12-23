"""Tests for synthetic modality kind skills, contract validation, and design integration."""

from __future__ import annotations

import base64
import json
import struct
import wave
from pathlib import Path
from typing import get_args

import pytest
from PIL import Image

from fi.alk.harness import config
from fi.alk.harness.contract import AgentContract, MODALITIES, known_modalities, validate_contract
from fi.alk.harness.design import parse as design_parse
from fi.alk.harness.design.tools import MODALITY_OPTIONS, approval_question
from fi.alk.harness.design.workspace import Design, Modality, Proposal

SYNTH_MODALITIES = ("ocr_document", "speech_asr", "multimodal_vqa", "procedural_sim")


def test_all_four_synth_kinds_discovered_by_known_modalities() -> None:
    accepted = known_modalities()
    for mod in SYNTH_MODALITIES:
        assert mod in accepted, f"{mod} not discovered by known_modalities()"
    # Built-in MODALITIES tuple must remain untouched so test_new_kind_needs_no_code stays green.
    for mod in SYNTH_MODALITIES:
        assert mod not in MODALITIES


@pytest.mark.parametrize("modality", SYNTH_MODALITIES)
def test_synth_kind_skill_reaches_builder_without_leaking(modality: str) -> None:
    skill_path = config.SKILLS_ROOT / "kinds" / f"{modality}.md"
    assert skill_path.is_file(), f"Missing kind file: {skill_path}"

    body = config.discovered_skills(modality=modality)
    assert "configure_materialization" in body
    assert "materialize_scenario" in body
    assert "materialize_batch" in body
    assert "submit_synthesis_spec" not in body
    assert "/work/authoring/synthesis.json" not in body
    assert "SQLite" in body

    # Verify other synthetic kind files do not leak into this modality.
    for other in SYNTH_MODALITIES:
        if other == modality:
            continue
        assert f"applies_to: modality={other}" not in body
        assert f"An `{other}` environment" not in body
        assert f"A `{other}` environment" not in body


@pytest.mark.parametrize("modality", SYNTH_MODALITIES)
def test_validate_contract_accepts_toolless_synthetic_contract(modality: str) -> None:
    contract = AgentContract(
        agent=f"demo-{modality}-agent",
        modality=modality,
        tools=[],
        dependencies=[],
        real_use_cases=[],
    )
    problems = validate_contract(contract)
    assert problems == [], f"Unexpected contract problems for {modality}: {problems}"


def test_validate_contract_preserves_chat_and_voice_rules() -> None:
    chat_missing_uc = AgentContract(
        agent="support-bot",
        modality="chat",
        tools=[],
        dependencies=[],
        real_use_cases=[],
    )
    assert "no-use-cases" in validate_contract(chat_missing_uc)

    voice_missing_uc = AgentContract(
        agent="phone-bot",
        modality="voice",
        tools=[],
        dependencies=[],
        real_use_cases=[],
    )
    assert "no-use-cases" in validate_contract(voice_missing_uc)

    synth_empty_agent = AgentContract(
        agent="   ",
        modality="ocr_document",
        tools=[],
        dependencies=[],
    )
    assert "empty:agent" in validate_contract(synth_empty_agent)


def test_design_modality_widened_with_chat_and_voice_preserved() -> None:
    literal_values = set(get_args(Modality))
    assert {"chat", "voice", *SYNTH_MODALITIES}.issubset(literal_values)

    option_ids = [opt["id"] for opt in MODALITY_OPTIONS]
    assert option_ids[:2] == ["chat", "voice"]
    for mod in SYNTH_MODALITIES:
        assert mod in option_ids
        design = Design(name="synth_demo", modality=mod)
        assert design.modality == mod
        proposal = Proposal(
            one_liner="Synthetic benchmark",
            summary="Build synthetic environment",
            modality=mod,
            use_cases=["Evaluate model accuracy"],
        )
        question = approval_question("synth_demo", proposal)
        assert "Agent type: Chat" not in question
        assert "Agent type:" in question


def _make_png(path: Path, width: int = 320, height: int = 200) -> bytes:
    img = Image.new("RGB", (width, height), color=(18, 92, 164))
    img.save(path, format="PNG")
    return path.read_bytes()


def _make_jpeg(path: Path, width: int = 240, height: int = 120) -> bytes:
    img = Image.new("RGB", (width, height), color=(200, 40, 60))
    img.save(path, format="JPEG", quality=85)
    return path.read_bytes()


def _make_wav(
    path: Path, *, sample_rate: int = 16000, channels: int = 1, duration_s: float = 0.25
) -> bytes:
    n_frames = int(sample_rate * duration_s)
    pcm = struct.pack("<" + "h" * (n_frames * channels), *([1234] * (n_frames * channels)))
    with wave.open(str(path), "wb") as writer:
        writer.setnchannels(channels)
        writer.setsampwidth(2)
        writer.setframerate(sample_rate)
        writer.writeframes(pcm)
    return path.read_bytes()


@pytest.mark.parametrize("ext", [".png", ".jpg", ".jpeg"])
def test_design_parse_accepts_image_samples_without_leaking_bytes(
    tmp_path: Path, ext: str
) -> None:
    sample_path = tmp_path / f"invoice_ref{ext}"
    raw_bytes = _make_png(sample_path, 320, 200) if ext == ".png" else _make_jpeg(sample_path, 240, 120)

    kind, parts = design_parse.parse(sample_path)
    assert kind == "sample"
    assert len(parts) == 1
    part_title, content = parts[0]
    assert part_title == "metadata"
    assert isinstance(content, str)

    meta = json.loads(content)
    assert meta["style_only"] is True
    assert meta["media_type"] == "image"
    assert meta["format"] == ("PNG" if ext == ".png" else "JPEG")
    assert meta["width"] == (320 if ext == ".png" else 240)
    assert meta["height"] == (200 if ext == ".png" else 120)
    assert meta["size_bytes"] == len(raw_bytes)

    # Verify CLI main() writes parts.json + metadata.md and never embeds raw/base64 media.
    out_dir = tmp_path / f"parsed-{ext.lstrip('.')}"
    assert design_parse.main([str(sample_path), str(out_dir)]) == 0
    parts_index = json.loads((out_dir / "parts.json").read_text(encoding="utf-8"))
    assert parts_index["kind"] == "sample"
    assert parts_index["parts"][0]["kind"] == "text"
    written_text = (out_dir / f"{parts_index['parts'][0]['name']}.md").read_text(encoding="utf-8")
    encoded_prefix = base64.b64encode(raw_bytes[:64]).decode("ascii")
    assert encoded_prefix not in written_text
    assert "data:image" not in written_text


def test_design_parse_accepts_wav_sample_without_leaking_bytes(tmp_path: Path) -> None:
    wav_path = tmp_path / "call_sample.wav"
    raw_bytes = _make_wav(wav_path, sample_rate=16000, channels=1, duration_s=0.5)

    kind, parts = design_parse.parse(wav_path)
    assert kind == "sample"
    assert len(parts) == 1
    meta = json.loads(parts[0][1])
    assert meta["style_only"] is True
    assert meta["media_type"] == "audio"
    assert meta["format"] == "WAV"
    assert meta["sample_rate"] == 16000
    assert meta["channels"] == 1
    assert meta["duration_seconds"] == pytest.approx(0.5, abs=0.01)
    assert meta["size_bytes"] == len(raw_bytes)

    out_dir = tmp_path / "parsed-wav"
    assert design_parse.main([str(wav_path), str(out_dir)]) == 0
    parts_index = json.loads((out_dir / "parts.json").read_text(encoding="utf-8"))
    assert parts_index["kind"] == "sample"
    written_text = (out_dir / f"{parts_index['parts'][0]['name']}.md").read_text(encoding="utf-8")
    encoded_prefix = base64.b64encode(raw_bytes[:64]).decode("ascii")
    assert encoded_prefix not in written_text
    assert "data:audio" not in written_text


def test_design_parse_rejects_spoofed_media_signature(tmp_path: Path) -> None:
    fake_png = tmp_path / "not_a_png.png"
    fake_png.write_bytes(b"plain text pretending to be png")
    with pytest.raises(design_parse.DocumentError):
        design_parse.parse(fake_png)

    fake_wav = tmp_path / "not_a_wav.wav"
    fake_wav.write_bytes(b"not a riff wave file")
    with pytest.raises(design_parse.DocumentError):
        design_parse.parse(fake_wav)
