"""Tests for builder submit_synthesis_spec MCP tool and handle_submit_synthesis_spec helper."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fi.alk.harness.hosted_chat_entrypoint import (
    HostedChatRuntime,
    SYNTHESIS_PREVIEW_DIRNAME,
    SYNTHESIS_SPEC_FILENAME,
    SYNTHESIS_SPEC_SCHEMA_VERSION,
    handle_submit_synthesis_spec,
)
from fi.alk.synth.spec import SynthSpec


def _parse_tool_output(result: dict[str, Any]) -> dict[str, Any]:
    assert "content" in result and result["content"]
    return json.loads(result["content"][0]["text"])


def test_handle_submit_synthesis_spec_ocr_document(tmp_path: Path) -> None:
    args = {
        "modality": "ocr_document",
        "domain": "invoice",
        "count": 20,
        "seed": 7,
        "splits": [0.8, 0.1, 0.1],
        "languages": ["en"],
        "difficulty": "medium",
        "perturb_profile": "office_scan",
        "field_schema": {"invoice_number": "string", "total_amount": "currency"},
    }
    result = handle_submit_synthesis_spec(args, tmp_path)
    assert result["is_error"] is False
    payload = _parse_tool_output(result)

    expected_spec = SynthSpec.model_validate(args)
    assert payload["ok"] is True
    assert payload["schema_version"] == SYNTHESIS_SPEC_SCHEMA_VERSION
    assert payload["spec_digest"] == expected_spec.spec_digest
    assert payload["modality"] == "ocr_document"
    assert payload["domain"] == "invoice"
    assert payload["count"] == 20
    assert payload["splits"] == [0.8, 0.1, 0.1]
    assert 1 <= len(payload["preview"]) <= 3
    assert len(payload["preview_files"]) == len(payload["preview"])

    synthesis_file = tmp_path / SYNTHESIS_SPEC_FILENAME
    assert synthesis_file.is_file()
    saved = json.loads(synthesis_file.read_text(encoding="utf-8"))
    assert saved["schema_version"] == SYNTHESIS_SPEC_SCHEMA_VERSION
    assert saved["spec"]["modality"] == "ocr_document"
    assert saved["spec"]["domain"] == "invoice"
    assert len(saved["preview"]) == len(payload["preview"])

    for preview_file in payload["preview_files"]:
        path = Path(preview_file)
        assert path.is_file()
        assert path.parent == tmp_path / SYNTHESIS_PREVIEW_DIRNAME
        assert path.stat().st_size > 0


def test_handle_submit_synthesis_spec_ocr_chromium_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fi.alk.synth.document import factory as doc_factory

    def _boom(_spec: Any) -> Any:
        raise RuntimeError("Chromium binary missing in chat sandbox")

    monkeypatch.setattr(doc_factory, "generate_document_rows", _boom)

    result = handle_submit_synthesis_spec(
        {"modality": "ocr_document", "domain": "receipt", "count": 10},
        tmp_path,
    )
    assert result["is_error"] is False
    payload = _parse_tool_output(result)
    assert payload["ok"] is True
    assert len(payload["preview"]) == 3
    assert all(item["preview_mode"] == "metadata_fallback" for item in payload["preview"])
    assert any("Chromium" in w for w in payload["warnings"])
    assert (tmp_path / SYNTHESIS_SPEC_FILENAME).is_file()


def test_handle_submit_synthesis_spec_speech_asr_without_cloud_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Ensure no cloud TTS credentials are present in the environment so fallback is exercised cleanly.
    for env_var in (
        "GOOGLE_APPLICATION_CREDENTIALS",
        "VERTEX_TTS_ACCESS_TOKEN",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "CARTESIA_API_KEY",
        "OPENAI_API_KEY",
    ):
        monkeypatch.delenv(env_var, raising=False)

    result = handle_submit_synthesis_spec(
        {
            "modality": "speech_asr",
            "domain": "clinic_intake",
            "count": 25,
            "languages": ["en"],
            "perturb_profile": "clean",
            "tts_backend": "vertex",
        },
        tmp_path,
    )
    assert result["is_error"] is False
    payload = _parse_tool_output(result)
    assert payload["ok"] is True
    assert payload["modality"] == "speech_asr"
    assert payload["evaluation_only"] is True
    assert len(payload["preview"]) == 3
    assert payload["warnings"], "Expected non-fatal warning when cloud TTS keys are absent"
    for item in payload["preview"]:
        assert item["spoken_form"]
        assert Path(item["file"]).is_file()
    assert (tmp_path / SYNTHESIS_SPEC_FILENAME).is_file()


def test_handle_submit_synthesis_spec_multimodal_vqa(tmp_path: Path) -> None:
    result = handle_submit_synthesis_spec(
        {
            "modality": "multimodal_vqa",
            "domain": "charts",
            "count": 12,
            "seed": 11,
            "difficulty": "mixed",
        },
        tmp_path,
    )
    assert result["is_error"] is False
    payload = _parse_tool_output(result)
    assert payload["ok"] is True
    assert payload["modality"] == "multimodal_vqa"
    assert payload["domain"] == "charts"
    assert 1 <= len(payload["preview"]) <= 3
    for path_str in payload["preview_files"]:
        assert Path(path_str).is_file()
    saved = json.loads((tmp_path / SYNTHESIS_SPEC_FILENAME).read_text(encoding="utf-8"))
    assert saved["spec"]["modality"] == "multimodal_vqa"
    assert saved["spec"]["domain"] == "charts"


def test_handle_submit_synthesis_spec_procedural_sim(tmp_path: Path) -> None:
    result = handle_submit_synthesis_spec(
        {
            "modality": "procedural_sim",
            "domain": "wordle",
            "count": 15,
            "seed": 99,
            "difficulty": "mixed",
        },
        tmp_path,
    )
    assert result["is_error"] is False
    payload = _parse_tool_output(result)
    assert payload["ok"] is True
    assert payload["modality"] == "procedural_sim"
    assert payload["domain"] == "wordle"
    assert len(payload["preview"]) == 3
    for item in payload["preview"]:
        assert item["domain"] == "wordle"
        assert Path(item["file"]).is_file()
    assert (tmp_path / SYNTHESIS_SPEC_FILENAME).is_file()


@pytest.mark.parametrize(
    "bad_args",
    [
        {"modality": "speech_asr", "domain": "clinic_intake", "tts_backend": "elevenlabs"},
        {"modality": "speech_asr", "domain": "clinic_intake", "tts_backend": "ElevenLabs"},
        {"modality": "speech_asr", "domain": "clinic_intake", "tts_backend": "eleven labs"},
        {"modality": "speech_asr", "domain": "clinic_intake", "tts_backend": "Eleven-Labs"},
        {"modality": "speech_asr", "domain": "clinic_intake", "tts_backend": "eleven_labs"},
        {"modality": "speech_asr", "domain": "clinic_intake", "tts_backend": "11labs"},
        {
            "modality": "speech_asr",
            "domain": "clinic_intake",
            "tts_backend": "auto",
            "extra": {"tts_provider": "eleven-labs"},
        },
        {
            "modality": "speech_asr",
            "domain": "clinic_intake",
            "tts_backend": "auto",
            "extra": {"tts_provider": "eleven labs"},
        },
    ],
)
def test_handle_submit_synthesis_spec_rejects_elevenlabs(
    tmp_path: Path, bad_args: dict[str, Any]
) -> None:
    result = handle_submit_synthesis_spec(bad_args, tmp_path)
    assert result["is_error"] is True
    payload = _parse_tool_output(result)
    assert payload["ok"] is False
    assert payload["error"] == "excluded_tts_backend"
    assert "elevenlabs" in payload["message"].lower()
    assert not (tmp_path / SYNTHESIS_SPEC_FILENAME).exists()


@pytest.mark.parametrize(
    "bad_args",
    [
        {"modality": "speech_asr", "domain": "clinic_intake", "tts_backend": "openai"},
        {"modality": "speech_asr", "domain": "clinic_intake", "tts_backend": "OpenAI"},
        {
            "modality": "speech_asr",
            "domain": "clinic_intake",
            "tts_backend": "auto",
            "extra": {"tts_provider": "openai"},
        },
    ],
)
def test_handle_submit_synthesis_spec_rejects_openai(
    tmp_path: Path, bad_args: dict[str, Any]
) -> None:
    result = handle_submit_synthesis_spec(bad_args, tmp_path)
    assert result["is_error"] is True
    payload = _parse_tool_output(result)
    assert payload["ok"] is False
    assert payload["error"] == "unsupported_hosted_tts_backend"
    assert not (tmp_path / SYNTHESIS_SPEC_FILENAME).exists()


@pytest.mark.parametrize(
    "bad_args",
    [
        {"modality": "unknown_kind", "domain": "invoice"},
        {"modality": "ocr_document", "domain": "invoice", "count": 0},
        {"modality": "ocr_document", "domain": "invoice", "splits": [0.5, 0.5, 0.5]},
        {"modality": "ocr_document", "domain": "not_a_real_domain"},
        {"modality": "ocr_document", "domain": "invoice", "perturb_profile": "invalid_scan"},
        {"modality": "multimodal_vqa", "domain": "unsupported_domain"},
        {"modality": "procedural_sim", "domain": "unsupported_sim"},
        {"modality": "ocr_document", "domain": "invoice", "unexpected_field": 123},
    ],
)
def test_handle_submit_synthesis_spec_rejects_invalid_specs(
    tmp_path: Path, bad_args: dict[str, Any]
) -> None:
    result = handle_submit_synthesis_spec(bad_args, tmp_path)
    assert result["is_error"] is True
    payload = _parse_tool_output(result)
    assert payload["ok"] is False
    assert not (tmp_path / SYNTHESIS_SPEC_FILENAME).exists()


def test_submit_synthesis_spec_registered_on_builder_platform_server(tmp_path: Path) -> None:
    fake_runtime = HostedChatRuntime.__new__(HostedChatRuntime)
    fake_runtime.workspace = tmp_path
    fake_runtime.reviewed = None
    fake_runtime.client = SimpleNamespace()
    fake_runtime.job = {}
    fake_runtime.stopping = asyncio.Event()
    fake_runtime._control_only = lambda: True  # type: ignore[method-assign]

    server = fake_runtime._builder_platform_server()
    tool_names = [spec.name for spec in server.tools]
    assert "submit_synthesis_spec" in tool_names

    tool_spec = next(spec for spec in server.tools if spec.name == "submit_synthesis_spec")
    props = tool_spec.input_schema["properties"]
    assert set(props["modality"]["enum"]) == {
        "ocr_document",
        "speech_asr",
        "multimodal_vqa",
        "procedural_sim",
    }
    assert "elevenlabs" not in props["tts_backend"]["enum"]
    assert "openai" not in props["tts_backend"]["enum"]
    assert [v for v in props["tts_backend"]["enum"] if v is not None] == [
        "auto",
        "vertex",
        "gemini",
        "cartesia",
    ]

    # Invoke the registered async MCP handler directly without spinning up a subprocess.
    result = asyncio.run(
        tool_spec.handler(
            {
                "modality": "procedural_sim",
                "domain": "cards",
                "count": 10,
                "difficulty": "easy",
            }
        )
    )
    assert result["is_error"] is False
    payload = _parse_tool_output(result)
    assert payload["ok"] is True
    assert payload["modality"] == "procedural_sim"
    assert payload["domain"] == "cards"
    assert (tmp_path / SYNTHESIS_SPEC_FILENAME).is_file()
