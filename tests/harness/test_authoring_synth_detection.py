"""Tests for Wave 2C: source/GitHub modality detection, media_input binding, and materialization exposure."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from fi.alk.harness.authoring_entrypoint import detect_and_apply_source_input_modality
from fi.alk.harness.cli import (
    after_contract,
    apply_input_modality,
    attach_materialization_server,
    build_parser,
    resolve_input_modality,
)
from fi.alk.harness.contract import (
    CONTRACT_FILE,
    INPUT_MODALITIES,
    MEDIA_INPUT_MODES,
    MODALITIES,
    AgentContract,
    saved_contract,
    validate_contract,
    write_contract,
)
from fi.alk.harness.scenario_tools import (
    MATERIALIZATION_SERVER,
    MATERIALIZATION_TOOL_NAMES,
    TOOL_NAMES,
    materialization_tool_server,
    scenario_tools,
)


def _base_contract(**overrides) -> AgentContract:
    defaults = {
        "agent": "invoice_agent",
        "one_liner": "Extracts fields from uploaded documents",
        "modality": "chat",
        "real_use_cases": ["Extract invoice totals and vendor GSTIN"],
    }
    defaults.update(overrides)
    return AgentContract(**defaults)


def _write_files(root: Path, files: dict[str, str]) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    for rel, content in files.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    return root


# ---------------------------------------------------------------------------
# 1. AgentContract input_modality & media_input round-trip and backwards compat
# ---------------------------------------------------------------------------


def test_modalities_constant_unchanged_and_backwards_compatible_serialization(tmp_path: Path):
    assert MODALITIES == ("voice", "chat", "browser")
    assert set(INPUT_MODALITIES) == {
        "text",
        "ocr_document",
        "speech_asr",
        "multimodal_vqa",
        "procedural_sim",
    }
    assert set(MEDIA_INPUT_MODES) == {"content_parts", "file_path", "both", "cli_arg"}

    # Legacy contract.json without input_modality or media_input loads cleanly.
    legacy_payload = {
        "agent": "legacy_bot",
        "one_liner": "Handles support tickets",
        "modality": "chat",
        "real_use_cases": ["Answer billing questions"],
    }
    (tmp_path / CONTRACT_FILE).write_text(json.dumps(legacy_payload), encoding="utf-8")
    loaded = saved_contract(tmp_path)
    assert loaded is not None
    assert loaded.input_modality is None
    assert loaded.media_input is None

    # Unset fields are omitted from serialized JSON so existing fingerprints stay unchanged.
    dumped = loaded.model_dump()
    assert "input_modality" not in dumped
    assert "media_input" not in dumped


def test_contract_roundtrip_with_input_modality_and_media_input(tmp_path: Path):
    binding = {
        "entry": "src/extract.py:extract_invoice",
        "mode": "both",
        "path_param": "invoice_path",
        "answer_mapping": {"total_amount": "invoice_total", "vendor": "vendor_name"},
    }
    contract = _base_contract(
        input_modality="ocr_document",
        media_input=binding,
    )
    write_contract(contract, tmp_path)

    raw = json.loads((tmp_path / CONTRACT_FILE).read_text(encoding="utf-8"))
    assert raw["modality"] == "chat"
    assert raw["input_modality"] == "ocr_document"
    assert raw["media_input"] == binding

    reloaded = saved_contract(tmp_path)
    assert reloaded is not None
    assert reloaded.modality == "chat"
    assert reloaded.input_modality == "ocr_document"
    assert reloaded.media_input == binding
    assert validate_contract(reloaded) == []
    brief = reloaded.brief()
    assert "INPUT MODALITY: ocr_document" in brief
    assert "MEDIA INPUT BINDING:" in brief


def test_validate_contract_checks_media_input_and_preserves_browser_rules():
    bad_mode = _base_contract(
        input_modality="ocr_document",
        media_input={"entry": "app.py:run", "mode": "ftp", "path_param": None, "answer_mapping": {}},
    )
    assert any("media_input:invalid-mode:ftp" in p for p in validate_contract(bad_mode))

    bad_mapping = _base_contract(
        input_modality="ocr_document",
        media_input={"entry": "app.py:run", "mode": "both", "answer_mapping": {"a": 123}},
    )
    assert any("media_input:invalid-answer-mapping" in p for p in validate_contract(bad_mapping))

    # Browser channel rule still requires modality == "chat".
    bad_browser = _base_contract(modality="voice", environment_needs=["browser"])
    assert any("environment_needs:browser-needs-chat:voice" in p for p in validate_contract(bad_browser))


# ---------------------------------------------------------------------------
# 2. Understand stage auto-detection & explicit overrides
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("files", "expected"),
    [
        (
            {
                "extract.py": (
                    "import pytesseract\n"
                    "from pdf2image import convert_from_path\n"
                    "def extract_invoice(path):\n"
                    "    return pytesseract.image_to_string(convert_from_path(path)[0])\n"
                )
            },
            "ocr_document",
        ),
        (
            {
                "transcribe.py": (
                    "from faster_whisper import WhisperModel\n"
                    "model = WhisperModel('base')\n"
                    "def transcribe_audio(path):\n"
                    "    return list(model.transcribe(path))\n"
                )
            },
            "speech_asr",
        ),
        (
            {
                "charts.py": (
                    "def analyze_chart(image_url, question):\n"
                    "    # chart_qa visual question answering over bar_chart\n"
                    "    return {'type': 'image_url', 'question': question}\n"
                )
            },
            "multimodal_vqa",
        ),
        (
            {
                "planner.py": (
                    "from ortools.sat.python import cp_model\n"
                    "def solve_berth_schedule():\n"
                    "    solver = cp_model.CpSolver()\n"
                    "    return solver\n"
                )
            },
            "procedural_sim",
        ),
        (
            {
                "agent.py": (
                    "def answer_support(message: str) -> str:\n"
                    "    return f'Hello! You said: {message}'\n"
                )
            },
            None,
        ),
    ],
)
def test_after_contract_auto_detects_input_modality(
    tmp_path: Path, files: dict[str, str], expected: str | None
):
    repo = _write_files(tmp_path / "repo", files)
    out = tmp_path / "out"
    write_contract(_base_contract(), out)

    after_contract(out, repo, job=None)

    loaded = saved_contract(out)
    assert loaded is not None
    assert loaded.modality == "chat"
    assert loaded.input_modality == expected


def test_input_modality_explicit_override_and_auto_behavior(tmp_path: Path):
    ocr_repo = _write_files(
        tmp_path / "ocr_repo",
        {
            "ocr.py": (
                "import pytesseract\n"
                "def read_invoice(path): return pytesseract.image_to_string(path)\n"
            )
        },
    )

    # 1. Explicit CLI override locks modality even when source signals say OCR.
    out_cli = tmp_path / "out_cli"
    write_contract(_base_contract(), out_cli)
    apply_input_modality(out_cli, ocr_repo, override="speech_asr")
    assert saved_contract(out_cli).input_modality == "speech_asr"

    # 2. Explicit job metadata override locks modality.
    out_meta = tmp_path / "out_meta"
    write_contract(_base_contract(), out_meta)
    job = SimpleNamespace(metadata={"input_modality": "procedural_sim"}, source=None)
    apply_input_modality(out_meta, ocr_repo, job=job)
    assert saved_contract(out_meta).input_modality == "procedural_sim"

    # 3. Explicit "text" override suppresses OCR auto-detection.
    out_text = tmp_path / "out_text"
    write_contract(_base_contract(), out_text)
    apply_input_modality(out_text, ocr_repo, override="text")
    assert saved_contract(out_text).input_modality == "text"

    # 4. "auto" runs detect_synth_modality and detects OCR.
    out_auto = tmp_path / "out_auto"
    write_contract(_base_contract(), out_auto)
    auto_job = SimpleNamespace(metadata={"input_modality": "auto"}, source=None)
    detect_and_apply_source_input_modality(
        ocr_repo, out_auto, job=auto_job, input_modality="auto"
    )
    assert saved_contract(out_auto).input_modality == "ocr_document"

    # 5. Subfolder scoping on monorepo.
    mono = _write_files(
        tmp_path / "mono",
        {
            "agents/ocr/app.py": "import pytesseract\ndef run(p): return pytesseract.image_to_string(p)\n",
            "agents/chat/app.py": "def run(msg): return 'ok'\n",
        },
    )
    ocr_sub_job = SimpleNamespace(
        metadata={}, source=SimpleNamespace(subfolder="agents/ocr")
    )
    chat_sub_job = SimpleNamespace(
        metadata={}, source=SimpleNamespace(subfolder="agents/chat")
    )
    assert resolve_input_modality(mono, job=ocr_sub_job)[0] == "ocr_document"
    assert resolve_input_modality(mono, job=chat_sub_job)[0] is None

    # 6. Invalid override fails loudly.
    with pytest.raises(ValueError, match="Unsupported input_modality"):
        resolve_input_modality(ocr_repo, override="hologram")


def test_cli_parsers_accept_input_modality_flag():
    parser = build_parser()
    for cmd in (
        ["understand", "--name", "a", "--path", ".", "--input-modality", "ocr_document"],
        ["auto", "--path", ".", "--input-modality", "auto"],
        ["author", "--path", ".", "--out", "/tmp/x", "--input-modality", "speech_asr"],
    ):
        parsed = parser.parse_args(cmd)
        assert parsed.input_modality == cmd[-1]


# ---------------------------------------------------------------------------
# 3. bind_media_input authoring tool validation & persistence
# ---------------------------------------------------------------------------


def test_bind_media_input_tool_validates_and_persists(tmp_path: Path):
    assert "bind_media_input" in TOOL_NAMES
    contract = _base_contract(input_modality="ocr_document")
    write_contract(contract, tmp_path)

    server, _kept = scenario_tools(contract, tmp_path, tmp_path, wanted=3)
    tool_by_name = {spec.name: spec for spec in server.tools}
    assert "bind_media_input" in tool_by_name
    handler = tool_by_name["bind_media_input"].handler

    # Valid call with explicit fields.
    ok_res = asyncio.run(
        handler(
            {
                "entry": "src/invoice.py:extract",
                "mode": "file_path",
                "path_param": "doc_path",
                "answer_mapping": {"total_amount": "invoice_total"},
            }
        )
    )
    assert not ok_res.get("is_error")
    payload = json.loads(ok_res["content"][0]["text"])
    assert payload["ok"] is True
    assert payload["media_input"] == {
        "entry": "src/invoice.py:extract",
        "mode": "file_path",
        "path_param": "doc_path",
        "answer_mapping": {"total_amount": "invoice_total"},
    }
    persisted = saved_contract(tmp_path)
    assert persisted is not None
    assert persisted.media_input == payload["media_input"]

    # Default mode="both" and omitted optional fields.
    default_res = asyncio.run(handler({"entry": "cli.py"}))
    assert not default_res.get("is_error")
    default_payload = json.loads(default_res["content"][0]["text"])
    assert default_payload["media_input"] == {
        "entry": "cli.py",
        "mode": "both",
        "path_param": None,
        "answer_mapping": {},
    }

    # Invalid mode is rejected without overwriting contract.json.
    bad_mode = asyncio.run(handler({"entry": "cli.py", "mode": "invalid_mode"}))
    assert bad_mode.get("is_error") is True
    assert saved_contract(tmp_path).media_input["mode"] == "both"

    # Invalid answer_mapping (non-string value or non-dict) is rejected.
    bad_map_val = asyncio.run(
        handler({"entry": "cli.py", "mode": "both", "answer_mapping": {"k": 42}})
    )
    assert bad_map_val.get("is_error") is True
    bad_map_type = asyncio.run(
        handler({"entry": "cli.py", "mode": "both", "answer_mapping": ["a", "b"]})
    )
    assert bad_map_type.get("is_error") is True

    # Blank entry is rejected.
    bad_entry = asyncio.run(handler({"entry": "   "}))
    assert bad_entry.get("is_error") is True

    # Invalid path_param (not a Python identifier) is rejected.
    bad_param = asyncio.run(
        handler({"entry": "cli.py", "mode": "file_path", "path_param": "../bad param"})
    )
    assert bad_param.get("is_error") is True


# ---------------------------------------------------------------------------
# 4. Materialization tool server exposure in code-authoring sessions
# ---------------------------------------------------------------------------


def test_materialization_server_exposed_only_for_synthetic_input_modalities(tmp_path: Path):
    # Non-synthetic contracts get no materialization server.
    for mod in (None, "text"):
        c = _base_contract(input_modality=mod)
        assert materialization_tool_server(c, tmp_path) is None
        fake_stage = SimpleNamespace(
            spec=SimpleNamespace(servers={}, workers={}, system_prompt="base")
        )
        assert attach_materialization_server(fake_stage, c, tmp_path) is False
        assert MATERIALIZATION_SERVER not in fake_stage.spec.servers

    # Synthetic contract gets the real DesignTools materialization server.
    synth_contract = _base_contract(input_modality="ocr_document")
    write_contract(synth_contract, tmp_path)
    worker = SimpleNamespace(servers={})
    fake_stage = SimpleNamespace(
        spec=SimpleNamespace(
            servers={},
            workers={"writer": worker},
            system_prompt="base prompt",
        )
    )
    assert attach_materialization_server(fake_stage, synth_contract, tmp_path) is True
    assert MATERIALIZATION_SERVER in fake_stage.spec.servers
    assert MATERIALIZATION_SERVER in worker.servers
    assert "ocr_document" in fake_stage.spec.system_prompt
    assert "bind_media_input" in fake_stage.spec.system_prompt

    mat_server = fake_stage.spec.servers[MATERIALIZATION_SERVER]
    mat_tools = {spec.name: spec for spec in mat_server.tools}
    assert set(mat_tools) == set(MATERIALIZATION_TOOL_NAMES)

    # Calling configure_materialization executes the real DesignTools handler without needing design.json.
    cfg_res = asyncio.run(
        mat_tools["configure_materialization"].handler(
            {
                "domain": "invoice",
                "languages": ["en"],
                "field_schema": {"invoice_total": "currency", "gstin": "string"},
            }
        )
    )
    assert not cfg_res.get("is_error"), cfg_res
    cfg_payload = json.loads(cfg_res["content"][0]["text"])
    assert cfg_payload["ok"] is True
    assert cfg_payload["modality"] == "ocr_document"
    assert "mutation_catalog" in cfg_payload
    assert "html_data_gt_skeleton" in cfg_payload
    assert (tmp_path / "materialization_config.json").is_file()
    # Original code-authoring contract.json remains intact with input_modality preserved.
    assert saved_contract(tmp_path).input_modality == "ocr_document"
