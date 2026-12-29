"""Tests for Wave 2D: Mode 1 Sample-Guided Design & Mixed PDF+PNG Fix.

Covers:
1. Mixed PDF + PNG / Audio uploads (W0-4):
   - `DocumentRecord.is_image` / `is_audio` / `is_media`
   - `Design.reviewable_documents` excludes both images and audio
   - `_validate_receipt()` passes when receipt covers only reviewed text/PDF docs
     while raw PNG/WAV samples are staged alongside
   - `hosted._parse_sample_documents` + `_merge_parsed_samples` invoke `parse_documents`
     only over sample-class media files into `documents-text/` without touching PDFs
2. `inspect_sample(name)` tool:
   - Registered on `DesignTools.server()` only for `SYNTHETIC_MODALITIES`
   - Rejects path traversal
   - `personal_data_mode` gating (`synthetic_replace` / unset -> metadata-only, zero model calls;
     `none` / `keep` -> invokes vision model, logs model used, scrubs PII to `<redacted:type>`)
   - Offline deterministic local fallback when no API key / evaluator is configured
   - Audio sample inspection (duration, sample_rate, channels, estimated SNR, noise_class,
     optional PII-redacted transcript gated on `personal_data_mode`)
   - Caching inside `documents-text/_inspections/` outside the design workspace (INV-1)
3. Sample-derived defaults & dead-config cleanup (`design/materialization.py`):
   - `configure_materialization_workspace` calls `infer_synth_spec(samples=...)` to prefill
     `default_scan_profile`, `default_acoustic_profile`, and `target_sample_rate` when omitted,
     while respecting explicit designer overrides (and never leaking paths into config: INV-1)
   - `default_difficulty`, `default_scan_profile`, `default_acoustic_profile`,
     `target_sample_rate`, and `extra` in `materialization_config.json` are applied by
     `materialize_scenario_in_workspace`, `materialize_batch_in_workspace`, and
     `preview_materialization_in_workspace` when omitted by a scenario
   - `MUTATION_CATALOGS` ranges and `multimodal_vqa.qa_types` / `ui_task_types` match
     actual supported parameters in `synth/multimodal/{qa,ui}.py` and `image_perturb.py`
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import logging
import math
import struct
import wave
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest
from PIL import Image

from fi.alk.harness.design import hosted as hosted_mod
from fi.alk.harness.design import materialization as mat_mod
from fi.alk.harness.design.contract import design_contract
from fi.alk.harness.design.documents import parsed_root
from fi.alk.harness.design.reviewed_sources import _validate_receipt
from fi.alk.harness.design.tools import DesignTools
from fi.alk.harness.design.workspace import (
    Design,
    DocumentRecord,
    Proposal,
    load_design,
    open_design,
    save_design,
)
from fi.alk.harness.releases import ReleaseError
from fi.alk.harness.world.runtime import GeneratedWorld
from fi.alk.synth.materialize import MaterializationResult


def _parse_tool(result: dict[str, Any]) -> dict[str, Any]:
    assert result.get("content"), result
    return json.loads(result["content"][0]["text"])


def _write_png(
    path: Path,
    *,
    width: int = 400,
    height: int = 240,
    mode: str = "RGB",
    fill: Any = (240, 240, 240),
    noise_sigma: float = 0.0,
) -> bytes:
    path.parent.mkdir(parents=True, exist_ok=True)
    if mode == "1":
        img = Image.new("1", (width, height), color=1)
    elif mode == "L":
        arr = np.full((height, width), int(fill) if isinstance(fill, int) else 200, dtype=np.float32)
        if noise_sigma > 0:
            rng = np.random.default_rng(7)
            arr = np.clip(arr + rng.normal(0.0, noise_sigma, size=arr.shape), 0, 255)
        img = Image.fromarray(arr.astype(np.uint8), mode="L")
    else:
        arr = np.full((height, width, 3), fill, dtype=np.float32)
        if noise_sigma > 0:
            rng = np.random.default_rng(7)
            arr = np.clip(arr + rng.normal(0.0, noise_sigma, size=arr.shape), 0, 255)
        img = Image.fromarray(arr.astype(np.uint8), mode="RGB")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    data = buf.getvalue()
    path.write_bytes(data)
    return data


def _write_wav(
    path: Path,
    *,
    sample_rate: int = 8000,
    duration_s: float = 1.0,
    channels: int = 1,
    tone_hz: float = 440.0,
    noise_amp: float = 0.01,
) -> bytes:
    path.parent.mkdir(parents=True, exist_ok=True)
    n_frames = int(sample_rate * duration_s)
    rng = np.random.default_rng(11)
    t = np.arange(n_frames, dtype=np.float64) / float(sample_rate)
    # Half silence/noise floor + half speech-like tone so percentile SNR is well-defined.
    sig = np.zeros(n_frames, dtype=np.float64)
    sig[n_frames // 3 :] = 0.45 * np.sin(2.0 * math.pi * tone_hz * t[n_frames // 3 :])
    sig += rng.normal(0.0, noise_amp, size=n_frames)
    pcm16 = np.clip(np.rint(sig * 32767.0), -32768, 32767).astype(np.int16)
    if channels == 2:
        pcm16 = np.repeat(pcm16[:, None], 2, axis=1).reshape(-1)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(struct.pack(f"<{pcm16.size}h", *pcm16.tolist()))
    data = buf.getvalue()
    path.write_bytes(data)
    return data


def _make_tools(
    workspace: Path,
    *,
    name: str = "sample_ocr_env",
    modality: str = "ocr_document",
    stage: str = "world",
    documents: list[DocumentRecord] | None = None,
    documents_dir: Path | None = None,
    personal_data_mode: str | None = None,
    vision_evaluator: Any = None,
) -> tuple[DesignTools, GeneratedWorld]:
    design = open_design(
        workspace,
        name=name,
        requirements="Extract structured fields matching uploaded invoice samples.",
        modality=modality,
        documents=documents or [],
        personal_data_mode=personal_data_mode,  # type: ignore[arg-type]
    )
    proposal = Proposal(
        one_liner="Sample-guided synthetic benchmark",
        summary="Matches uploaded invoice style and noise.",
        modality=modality,  # type: ignore[arg-type]
        use_cases=["Standard Invoices", "Degraded Scans"],
    )
    save_design(
        workspace,
        design.model_copy(update={"proposal": proposal, "stage": stage}),
    )
    world = GeneratedWorld()
    world.name = name
    world.tools = []
    world.handlers = {}

    async def _approve(_question: str, _options: list[dict[str, str]]) -> str:
        return "approve"

    contract = design_contract(workspace, load_design(workspace))
    tools = DesignTools(
        workspace,
        world,
        contract,
        approve=_approve,
        postgres_dsn=lambda: "postgresql://unused@localhost/unused",
        output=workspace / "design-output",
        view_proof=SimpleNamespace(scenario=lambda *_a, **_kw: "", definitions=lambda: []),
        documents_dir=documents_dir,
        personal_data_mode=personal_data_mode,
        vision_evaluator=vision_evaluator,
    )
    return tools, world


def _fake_mat_result(tag: str = "s1", media_kind: str = "image") -> MaterializationResult:
    raw = (
        b"\x89PNG\r\n\x1a\n" + tag.encode()
        if media_kind == "image"
        else (b"RIFF\x24\x00\x00\x00WAVEfmt " + tag.encode() if media_kind == "audio" else None)
    )
    return MaterializationResult(
        media_kind=media_kind,  # type: ignore[arg-type]
        media_mime="image/png" if media_kind == "image" else ("audio/wav" if media_kind == "audio" else None),
        media_bytes=raw,
        sample_rate=8000 if media_kind == "audio" else None,
        ground_truth={"fields": {"invoice_number": f"INV-{tag}"}},
        prompt="Extract invoice fields.",
        verifier_id="document_fields.v1",
        quality={"passed": True, "gate_results": [{"gate": "visibility", "passed": True}]},
        digest="sha256:" + hashlib.sha256((raw or b"") + tag.encode()).hexdigest(),
        metadata={"width": 860, "height": 1120},
    )


# --- 1. W0-4: Mixed PDF + PNG / Audio uploads -----------------------------------------------------


def test_document_record_media_classification_and_reviewable_documents() -> None:
    sha = "a" * 64
    pdf = DocumentRecord(id="d1", name="policy.pdf", file="policy.pdf", sha256=sha, size=100)
    csv = DocumentRecord(id="d2", name="schema.csv", file="schema.csv", sha256=sha, size=80)
    png = DocumentRecord(id="d3", name="invoice_01.png", file="invoice_01.png", sha256=sha, size=200)
    jpg = DocumentRecord(id="d4", name="receipt.JPG", file="receipt.JPG", sha256=sha, size=200)
    jpeg = DocumentRecord(id="d5", name="scan.jpeg", file="scan.jpeg", sha256=sha, size=200)
    wav = DocumentRecord(id="d6", name="call.wav", file="call.wav", sha256=sha, size=300)

    assert not pdf.is_image and not pdf.is_audio and not pdf.is_media
    assert not csv.is_media
    assert png.is_image and not png.is_audio and png.is_media
    assert jpg.is_image and jpg.is_media
    assert jpeg.is_image and jpeg.is_media
    assert wav.is_audio and not wav.is_image and wav.is_media

    design = Design(
        name="mixed_env",
        modality="ocr_document",
        documents=[pdf, csv, png, jpg, jpeg, wav],
    )
    assert [doc.file for doc in design.reviewable_documents] == ["policy.pdf", "schema.csv"]


def test_mixed_pdf_and_png_passes_validate_receipt() -> None:
    pdf_sha = hashlib.sha256(b"%PDF-1.4 policy").hexdigest()
    png_sha = hashlib.sha256(b"\x89PNG\r\n\x1a\ninvoice").hexdigest()
    wav_sha = hashlib.sha256(b"RIFF\x24\x00\x00\x00WAVE").hexdigest()

    design = Design(
        name="mixed_receipt_env",
        modality="ocr_document",
        documents=[
            DocumentRecord(id="pdf-1", name="policy.pdf", file="policy.pdf", sha256=pdf_sha, size=15),
            DocumentRecord(id="png-1", name="invoice_01.png", file="invoice_01.png", sha256=png_sha, size=16),
            DocumentRecord(id="wav-1", name="call_01.wav", file="call_01.wav", sha256=wav_sha, size=12),
        ],
    )
    snapshot_digest = "sha256:" + hashlib.sha256(b"reviewed-snapshot").hexdigest()
    reviewed = SimpleNamespace(
        snapshot_id="snap-1",
        snapshot_digest=snapshot_digest,
        sources=(
            SimpleNamespace(
                pin=SimpleNamespace(
                    source_id="src-pdf-1",
                    source_sha256=f"sha256:{pdf_sha}",
                    parser_revision="v1",
                    role="policy",
                ),
            ),
        ),
    )
    receipt = {
        "review_id": "rev-1",
        "snapshot_id": reviewed.snapshot_id,
        "snapshot_digest": reviewed.snapshot_digest,
        "bindings": [
            {
                "source_id": "src-pdf-1",
                "source_sha256": f"sha256:{pdf_sha}",
                "parser_revision": "v1",
                "role": "policy",
                "origin": {
                    "kind": "upload",
                    "document_id": "pdf-1",
                    "original_sha256": f"sha256:{pdf_sha}",
                },
            }
        ],
    }

    # Passes cleanly because invoice_01.png & call_01.wav are excluded from reviewable_documents.
    _validate_receipt(receipt, reviewed, design.reviewable_documents)

    # Adding an unreviewed text/PDF document still fails closed!
    extra_pdf = DocumentRecord(
        id="pdf-2", name="extra.pdf", file="extra.pdf", sha256="b" * 64, size=10
    )
    design_with_unreviewed_pdf = design.model_copy(
        update={"documents": [*design.documents, extra_pdf]}
    )
    with pytest.raises(ReleaseError) as exc_info:
        _validate_receipt(receipt, reviewed, design_with_unreviewed_pdf.reviewable_documents)
    assert exc_info.value.code == "source_review_receipt_mismatch"


def test_hosted_parse_sample_documents_parses_media_only_and_preserves_ids(tmp_path: Path) -> None:
    workspace = tmp_path / "authoring"
    workspace.mkdir()
    docs_dir = tmp_path / "documents"
    png_bytes = _write_png(docs_dir / "invoice_01.png", width=640, height=480)
    wav_bytes = _write_wav(docs_dir / "call_01.wav", sample_rate=16000, duration_s=0.5, channels=1)
    # Also place a non-media file to ensure _parse_sample_documents skips it.
    (docs_dir / "policy.txt").write_text("Confidential policy text", encoding="utf-8")

    parsed = hosted_mod._parse_sample_documents(docs_dir, workspace)
    assert {rec.file for rec in parsed} == {"invoice_01.png", "call_01.wav"}
    assert all(rec.kind == "sample" and not rec.error for rec in parsed)

    # Parsed metadata is written under documents-text/ (outside workspace).
    png_meta_path = parsed_root(workspace) / "invoice_01" / "metadata.md"
    wav_meta_path = parsed_root(workspace) / "call_01" / "metadata.md"
    assert png_meta_path.is_file()
    assert wav_meta_path.is_file()
    png_meta = json.loads(png_meta_path.read_text(encoding="utf-8"))
    wav_meta = json.loads(wav_meta_path.read_text(encoding="utf-8"))
    assert png_meta["width"] == 640 and png_meta["height"] == 480 and png_meta["format"] == "PNG"
    assert wav_meta["sample_rate"] == 16000 and wav_meta["channels"] == 1
    assert not (parsed_root(workspace) / "policy").exists()

    # Merging preserves job document IDs & SHA256s while enriching media metadata.
    job_docs = [
        DocumentRecord(
            id="uuid-png",
            name="invoice_01.png",
            file="invoice_01.png",
            sha256=hashlib.sha256(png_bytes).hexdigest(),
            size=len(png_bytes),
        ),
        DocumentRecord(
            id="uuid-wav",
            name="call_01.wav",
            file="call_01.wav",
            sha256=hashlib.sha256(wav_bytes).hexdigest(),
            size=len(wav_bytes),
        ),
    ]
    merged = hosted_mod._merge_parsed_samples(job_docs, parsed)
    assert [(d.id, d.file, d.kind) for d in merged] == [
        ("uuid-png", "invoice_01.png", "sample"),
        ("uuid-wav", "call_01.wav", "sample"),
    ]


# --- 2. inspect_sample(name): gating, PII redaction, audio, caching -------------------------------


def test_inspect_sample_registered_only_for_synthetic_modalities(tmp_path: Path) -> None:
    chat_tools, chat_world = _make_tools(tmp_path / "chat_ws", name="chat_env", modality="chat")
    ocr_tools, ocr_world = _make_tools(tmp_path / "ocr_ws", name="ocr_env", modality="ocr_document")
    try:
        assert "inspect_sample" not in {spec.name for spec in chat_tools.server().tools}
        assert "inspect_sample" in {spec.name for spec in ocr_tools.server().tools}
    finally:
        chat_world.close()
        ocr_world.close()


def test_inspect_sample_personal_data_mode_gating_and_pii_redaction_and_cache(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    docs_dir = tmp_path / "documents"
    png_bytes = _write_png(docs_dir / "invoice_sample.png", width=800, height=1000, noise_sigma=14.0)
    doc_record = DocumentRecord(
        id="doc-img-1",
        name="invoice_sample.png",
        file="invoice_sample.png",
        sha256=hashlib.sha256(png_bytes).hexdigest(),
        size=len(png_bytes),
    )

    calls: list[tuple[list[dict[str, Any]], str]] = []

    def fake_vision(messages: list[dict[str, Any]], model: str) -> dict[str, Any]:
        calls.append((messages, model))
        # Deliberately include raw PII + path to prove post-redaction scrubbing strips all of it!
        return {
            "layout_regions": ["header", "line_items_table", "totals_footer"],
            "field_labels": ["vendor_name", "contact_email", "phone", "grand_total"],
            "table_columns": ["Description", "Qty", "Unit Price", "Amount"],
            "language": "en",
            "script": "Latin",
            "currency": "USD",
            "visual_cues": {
                "stamps": True,
                "handwriting": False,
                "skew": "slight",
                "blur": "moderate",
                "notes": "Contact jane.doe@acme.com or +1-555-234-5678 SSN 123-45-6789 at /work/documents/invoice_sample.png",
            },
            "redacted_field_examples": {
                "vendor_name": "<redacted:organization>",
                "contact_email": "jane.doe@acme.com",
                "grand_total": "$42,100.00",
            },
        }

    # Case A: personal_data_mode="synthetic_replace" -> MUST NOT invoke external vision model!
    ws_gated = tmp_path / "ws_gated"
    tools_gated, world_gated = _make_tools(
        ws_gated,
        modality="ocr_document",
        documents=[doc_record],
        documents_dir=docs_dir,
        personal_data_mode="synthetic_replace",
        vision_evaluator=fake_vision,
    )
    try:
        res_gated = asyncio.run(tools_gated.inspect_sample({"name": "invoice_sample.png"}))
        assert not res_gated.get("is_error"), res_gated
        payload_gated = _parse_tool(res_gated)
        assert payload_gated["inspection_mode"] == "metadata_only"
        assert payload_gated["model_inspection_gated"] is True
        assert payload_gated["model_used"] is None
        assert payload_gated["width"] == 800 and payload_gated["height"] == 1000
        assert len(calls) == 0
    finally:
        world_gated.close()

    # Case B: personal_data_mode="none" -> invokes vision evaluator, logs model, scrubs PII, caches!
    ws_allowed = tmp_path / "ws_allowed"
    tools_allowed, world_allowed = _make_tools(
        ws_allowed,
        modality="ocr_document",
        documents=[doc_record],
        documents_dir=docs_dir,
        personal_data_mode="none",
        vision_evaluator=fake_vision,
    )
    try:
        with caplog.at_level(logging.INFO, logger="fi.alk.harness.design.tools"):
            res1 = asyncio.run(tools_allowed.inspect_sample({"name": "invoice_sample.png"}))
        assert not res1.get("is_error"), res1
        p1 = _parse_tool(res1)
        assert p1["inspection_mode"] == "vision_model"
        assert p1["model_inspection_gated"] is False
        assert p1["model_used"]
        assert p1["cached"] is False
        assert p1["layout_regions"] == ["header", "line_items_table", "totals_footer"]
        assert p1["table_columns"] == ["Description", "Qty", "Unit Price", "Amount"]
        assert p1["currency"] == "USD"
        assert len(calls) == 1
        assert any("inspect_sample: invoking vision model=" in rec.message for rec in caplog.records)

        # Verify ZERO raw customer PII or local file paths survived redaction.
        serialized = json.dumps(p1)
        for forbidden in ("jane.doe@acme.com", "555-234-5678", "123-45-6789", "/work/documents", "$42,100.00"):
            assert forbidden not in serialized, f"Leaked forbidden string {forbidden!r} in {serialized}"
        assert "<redacted:email>" in p1["visual_cues"]["notes"]
        assert "<redacted:phone>" in p1["visual_cues"]["notes"]
        assert "<redacted:ssn>" in p1["visual_cues"]["notes"]
        assert "<redacted:path>" in p1["visual_cues"]["notes"]
        assert p1["redacted_field_examples"]["vendor_name"] == "<redacted:organization>"
        assert p1["redacted_field_examples"]["contact_email"] == "<redacted:value>"
        assert p1["redacted_field_examples"]["grand_total"] == "<redacted:value>"

        # Cache lives inside documents-text/_inspections/ (OUTSIDE workspace -> INV-1 safe).
        inspections_dir = parsed_root(ws_allowed) / "_inspections"
        assert inspections_dir.is_dir()
        assert list(inspections_dir.glob("*.json"))
        assert not list(ws_allowed.rglob("*invoice_sample*"))

        # Second call hits cache without calling the vision evaluator again.
        res2 = asyncio.run(tools_allowed.inspect_sample({"name": "invoice_sample.png"}))
        assert not res2.get("is_error"), res2
        p2 = _parse_tool(res2)
        assert p2["cached"] is True
        assert len(calls) == 1

        # Path traversal is refused.
        bad = asyncio.run(tools_allowed.inspect_sample({"name": "../documents/invoice_sample.png"}))
        assert bad.get("is_error") is True
    finally:
        world_allowed.close()


def test_inspect_sample_audio_and_offline_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    docs_dir = tmp_path / "documents"
    wav_bytes = _write_wav(docs_dir / "intake_8k.wav", sample_rate=8000, duration_s=1.2, channels=1)
    doc_record = DocumentRecord(
        id="doc-wav-1",
        name="intake_8k.wav",
        file="intake_8k.wav",
        sha256=hashlib.sha256(wav_bytes).hexdigest(),
        size=len(wav_bytes),
    )

    def fake_asr(_messages: list[dict[str, Any]], _model: str) -> dict[str, Any]:
        return {
            "language": "en",
            "redacted_transcript": "Hi my email is patient@clinic.org and phone is 555-867-5309.",
        }

    ws = tmp_path / "ws_audio"
    tools, world = _make_tools(
        ws,
        name="speech_env",
        modality="speech_asr",
        documents=[doc_record],
        documents_dir=docs_dir,
        personal_data_mode="none",
        vision_evaluator=fake_asr,
    )
    try:
        res = asyncio.run(
            tools.inspect_sample({"name": "intake_8k.wav", "include_transcript": True})
        )
        assert not res.get("is_error"), res
        payload = _parse_tool(res)
        assert payload["media_type"] == "audio"
        assert payload["sample_rate"] == 8000
        assert payload["channels"] == 1
        assert payload["duration_seconds"] == pytest.approx(1.2, abs=0.05)
        assert payload["noise_class"] == "telephony_8k"
        assert isinstance(payload["estimated_snr_db"], float)
        assert payload["language"] == "en"
        assert "patient@clinic.org" not in (payload["redacted_transcript"] or "")
        assert "555-867-5309" not in (payload["redacted_transcript"] or "")
        assert "<redacted:email>" in payload["redacted_transcript"]
        assert "<redacted:phone>" in payload["redacted_transcript"]
    finally:
        world.close()

    # Offline fallback when no API key and no evaluator are configured.
    monkeypatch.delenv("AGENTCC_API_KEY", raising=False)
    monkeypatch.delenv("AGENTCC_BASE_URL", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    # Crisp high-contrast dark stripes on a bright white page -> recommended_scan_profile == "clean".
    clean_arr = np.full((1200, 1000, 3), 252, dtype=np.uint8)
    clean_arr[120:170, 80:920] = 20
    clean_arr[300:340, 80:880] = 25
    clean_arr[500:540, 80:880] = 25
    clean_buf = io.BytesIO()
    Image.fromarray(clean_arr, mode="RGB").save(clean_buf, format="PNG")
    png_bytes = clean_buf.getvalue()
    (docs_dir / "clean_doc.png").write_bytes(png_bytes)
    ws_offline = tmp_path / "ws_offline"
    tools_off, world_off = _make_tools(
        ws_offline,
        name="offline_ocr",
        modality="ocr_document",
        documents=[
            DocumentRecord(
                id="doc-clean",
                name="clean_doc.png",
                file="clean_doc.png",
                sha256=hashlib.sha256(png_bytes).hexdigest(),
                size=len(png_bytes),
            )
        ],
        documents_dir=docs_dir,
        personal_data_mode="none",
        vision_evaluator=None,
    )
    try:
        res_off = asyncio.run(tools_off.inspect_sample({"name": "clean_doc.png"}))
        assert not res_off.get("is_error"), res_off
        p_off = _parse_tool(res_off)
        assert p_off["inspection_mode"] == "local_metadata_fallback"
        assert p_off["width"] == 1000 and p_off["height"] == 1200
        assert p_off["recommended_scan_profile"] == "clean"
    finally:
        world_off.close()


# --- 3. Sample-derived defaults & dead-config readback --------------------------------------------


def test_configure_materialization_prefills_from_samples_and_respects_overrides(
    tmp_path: Path,
) -> None:
    # Image sample with 1-bit monochrome mode -> infer_synth_spec recommends "fax".
    ocr_docs = tmp_path / "ocr_case" / "documents"
    _write_png(ocr_docs / "fax_invoice.png", width=600, height=800, mode="1")
    ocr_ws = tmp_path / "ocr_case" / "authoring"
    ocr_ws.mkdir(parents=True)

    resp = mat_mod.configure_materialization_workspace(
        ocr_ws,
        design_name="fax_ocr_env",
        modality="ocr_document",
        args={"domain": "invoice"},
    )
    assert resp["config"]["default_scan_profile"] == "fax"
    assert resp["inferred_from_samples_count"] == 1
    # INV-1: zero sample paths/filenames in persisted materialization_config.json.
    raw_cfg = (ocr_ws / mat_mod.MATERIALIZATION_CONFIG).read_text(encoding="utf-8")
    assert "fax_invoice" not in raw_cfg
    assert str(ocr_docs) not in raw_cfg

    # Explicit override wins over inferred sample profile.
    resp_override = mat_mod.configure_materialization_workspace(
        ocr_ws,
        design_name="fax_ocr_env",
        modality="ocr_document",
        args={"domain": "invoice", "default_scan_profile": "phone_photo"},
    )
    assert resp_override["config"]["default_scan_profile"] == "phone_photo"

    # Audio 8kHz WAV sample -> infer_synth_spec prefills telephony_8k + target_sample_rate=8000.
    asr_docs = tmp_path / "asr_case" / "documents"
    _write_wav(asr_docs / "call_8k.wav", sample_rate=8000, duration_s=1.0)
    asr_ws = tmp_path / "asr_case" / "authoring"
    asr_ws.mkdir(parents=True)

    asr_resp = mat_mod.configure_materialization_workspace(
        asr_ws,
        design_name="telephony_asr_env",
        modality="speech_asr",
        args={"domain": "clinic_intake"},
    )
    assert asr_resp["config"]["default_acoustic_profile"] == "telephony_8k"
    assert asr_resp["config"]["target_sample_rate"] == 8000

    # Explicit target_sample_rate override is respected.
    asr_override = mat_mod.configure_materialization_workspace(
        asr_ws,
        design_name="telephony_asr_env",
        modality="speech_asr",
        args={
            "domain": "clinic_intake",
            "default_acoustic_profile": "office",
            "target_sample_rate": 16000,
        },
    )
    assert asr_override["config"]["default_acoustic_profile"] == "office"
    assert asr_override["config"]["target_sample_rate"] == 16000


def test_materialization_config_default_difficulty_and_extra_are_applied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "cfg_readback"
    ws.mkdir()
    mat_mod.configure_materialization_workspace(
        ws,
        design_name="cfg_ocr_env",
        modality="ocr_document",
        args={
            "domain": "invoice",
            "default_scan_profile": "fax",
            "default_difficulty": "hard",
            "field_schema": {"vendor_name": "string", "grand_total": "currency"},
            "extra": {"width": 1024, "height": 1400},
        },
    )

    seen_single: list[dict[str, Any]] = []
    seen_batch: list[list[dict[str, Any]]] = []

    def fake_one(directive: dict[str, Any], *, seed: int, split: str, cache_dir: Path | None) -> MaterializationResult:
        seen_single.append(directive)
        return _fake_mat_result("one")

    def fake_many(
        directives: list[dict[str, Any]], *, base_seed: int, splits: list[str], cache_dir: Path | None
    ) -> list[MaterializationResult]:
        seen_batch.append(list(directives))
        return [_fake_mat_result(f"b{i}") for i in range(len(directives))]

    monkeypatch.setattr(mat_mod, "_materialize_one", fake_one)
    monkeypatch.setattr(mat_mod, "_materialize_many", fake_many)

    # 1) materialize_scenario inherits defaults when omitted.
    summary, is_err = mat_mod.materialize_scenario_in_workspace(
        ws,
        design_name="cfg_ocr_env",
        modality="ocr_document",
        args={
            "name": "Defaulted Invoice",
            "brief": "Inherits workspace config defaults.",
            "use_case": "Standard Invoices",
            "materialization": {"type": "document", "spec": {"family": "invoice"}},
        },
    )
    assert not is_err, summary
    spec_single = seen_single[-1]["spec"]
    assert spec_single["difficulty"] == "hard"
    assert spec_single["perturb_profile"] == "fax"
    assert spec_single["width"] == 1024
    assert spec_single["height"] == 1400
    assert spec_single["field_schema"] == {"vendor_name": "string", "grand_total": "currency"}

    # 2) materialize_batch applies defaults to omitted items while preserving explicit overrides.
    batch_payload, batch_err = mat_mod.materialize_batch_in_workspace(
        ws,
        design_name="cfg_ocr_env",
        modality="ocr_document",
        args={
            "scenarios": [
                {
                    "name": "Batch Inherited",
                    "brief": "Uses defaults.",
                    "use_case": "Standard Invoices",
                    "materialization": {"type": "document", "spec": {"family": "invoice"}},
                },
                {
                    "name": "Batch Overridden",
                    "brief": "Overrides difficulty and profile.",
                    "use_case": "Standard Invoices",
                    "materialization": {
                        "type": "document",
                        "spec": {
                            "family": "receipt",
                            "difficulty": "easy",
                            "perturb_profile": "clean",
                            "width": 700,
                        },
                    },
                },
            ]
        },
    )
    assert not batch_err, batch_payload
    assert len(seen_batch) == 1
    first_spec, second_spec = seen_batch[0][0]["spec"], seen_batch[0][1]["spec"]
    assert first_spec["difficulty"] == "hard"
    assert first_spec["perturb_profile"] == "fax"
    assert first_spec["width"] == 1024
    assert second_spec["difficulty"] == "easy"
    assert second_spec["perturb_profile"] == "clean"
    assert second_spec["width"] == 700
    assert second_spec["height"] == 1400  # inherited when omitted

    # 3) preview_materialization also applies defaults.
    prev_payload, prev_err = mat_mod.preview_materialization_in_workspace(
        ws,
        modality="ocr_document",
        args={"materialization": {"type": "document", "spec": {"family": "invoice"}}},
    )
    assert not prev_err, prev_payload
    assert seen_single[-1]["spec"]["difficulty"] == "hard"
    assert seen_single[-1]["spec"]["perturb_profile"] == "fax"


def test_mutation_catalog_matches_actual_supported_parameters() -> None:
    vqa_catalog = mat_mod.MUTATION_CATALOGS["multimodal_vqa"]
    assert tuple(vqa_catalog["qa_types"]) == (
        "value_readoff",
        "argmax",
        "argmin",
        "difference",
        "sum",
        "ratio",
        "trend",
        "count",
        "legend_mapping",
    )
    assert tuple(vqa_catalog["ui_task_types"]) == (
        "fields",
        "layout",
        "mcq",
        "grounding",
        "table_qa",
    )
    assert "Chart visuals only" in vqa_catalog["visual_mutations"]["dual_axis_trap"]

    ocr_catalog = mat_mod.MUTATION_CATALOGS["ocr_document"]
    assert "0.0..0.95" in ocr_catalog["visual_mutations"]["torn_corner"]
    assert "0.0..1.0" in ocr_catalog["visual_mutations"]["partial_occlusion"]


# --- 4. P1-7, P1-8, P2-12, P2-14, P2-15 regressions -----------------------------------------------


def test_verify_hybrid_fact_consistency_handles_multiline_and_unicode_line_separators() -> None:
    facts = {
        "vendor_name": "Acme 'India' (West); -- HQ\nLine 2\r\nFloor 3\u2028Wing B",
        "address": "123 Main St\nSuite 400\nBengaluru",
        "gstin": "29ABCDE1234F1Z5",
        "grand_total": 12500.0,
    }
    world_bindings = {
        "tables": [
            {
                "table": "vendors",
                "columns": {
                    "gstin": "gstin",
                    "vendor_name": "vendor_name",
                    "address": "address",
                },
                "defaults": {"active": True},
            }
        ]
    }
    sql = mat_mod.generate_hybrid_world_seed_sql(
        facts, world_bindings, scenario_key="multiline_01"
    )
    gt = {"fields": dict(facts)}

    report = mat_mod.verify_hybrid_fact_consistency(
        facts, sql, gt, world_bindings=world_bindings
    )
    assert report["consistent"] is True, report
    assert report["mismatches"] == []

    report_no_wb = mat_mod.verify_hybrid_fact_consistency(facts, sql, gt)
    assert report_no_wb["consistent"] is True, report_no_wb

    tampered = sql.replace("Suite 400", "Suite 999")
    bad = mat_mod.verify_hybrid_fact_consistency(
        facts, tampered, gt, world_bindings=world_bindings
    )
    assert bad["consistent"] is False
    assert bad["mismatches"]


def test_hybrid_world_seed_sql_on_conflict_duplicate_key_safety() -> None:
    import sqlite3

    world_bindings = {
        "tables": [
            {
                "table": "vendors",
                "columns": {"gstin": "gstin", "vendor_name": "vendor_name"},
            },
            {
                "table": "invoices",
                "columns": {"invoice_no": "invoice_no", "vendor_gstin": "gstin"},
                "on_conflict": {"columns": ["invoice_no"], "action": "DO NOTHING"},
            },
        ]
    }
    sql1 = mat_mod.generate_hybrid_world_seed_sql(
        {"gstin": "29ABCDE1234F1Z5", "vendor_name": "Acme Corp", "invoice_no": "INV-1"},
        world_bindings,
        scenario_key="sc_1",
    )
    sql2 = mat_mod.generate_hybrid_world_seed_sql(
        {"gstin": "29ABCDE1234F1Z5", "vendor_name": "Acme Corp", "invoice_no": "INV-2"},
        world_bindings,
        scenario_key="sc_2",
    )
    assert "ON CONFLICT DO NOTHING;" in sql1
    assert 'ON CONFLICT ("invoice_no") DO NOTHING;' in sql1

    # Executing both scenarios' SQL into one shared DB with PRIMARY KEY on gstin succeeds cleanly.
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("CREATE TABLE vendors (gstin TEXT PRIMARY KEY, vendor_name TEXT)")
        conn.execute("CREATE TABLE invoices (invoice_no TEXT PRIMARY KEY, vendor_gstin TEXT)")
        conn.executescript(sql1 + "\n" + sql2)
        assert conn.execute("SELECT COUNT(*) FROM vendors").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM invoices").fetchone()[0] == 2
    finally:
        conn.close()

    # Consistency check accepts ON CONFLICT ("col") DO NOTHING.
    report = mat_mod.verify_hybrid_fact_consistency(
        {"gstin": "29ABCDE1234F1Z5", "vendor_name": "Acme Corp", "invoice_no": "INV-1"},
        sql1,
        {"fields": {"gstin": "29ABCDE1234F1Z5", "invoice_no": "INV-1"}},
        world_bindings=world_bindings,
    )
    assert report["consistent"] is True, report

    # Explicit on_conflict: False omits ON CONFLICT clause.
    strict_sql = mat_mod.generate_hybrid_world_seed_sql(
        {"gstin": "29ABCDE1234F1Z5"},
        {
            "tables": [
                {
                    "table": "vendors",
                    "columns": {"gstin": "gstin"},
                    "on_conflict": False,
                }
            ]
        },
    )
    assert "ON CONFLICT" not in strict_sql

    # Unsafe on_conflict clause is rejected eagerly by validate_world_bindings.
    with pytest.raises(ValueError, match="unsupported on_conflict"):
        mat_mod.validate_world_bindings(
            {
                "tables": [
                    {
                        "table": "vendors",
                        "columns": {"gstin": "gstin"},
                        "on_conflict": "DO NOTHING; DROP TABLE vendors",
                    }
                ]
            }
        )


def test_materialization_remap_answer_fields_collision_safe() -> None:
    chained = mat_mod.remap_answer_fields(
        {"amount": 100, "total": 118, "currency": "INR"},
        {"amount": "total", "total": "grand_total"},
    )
    assert chained == {"total": 100, "grand_total": 118, "currency": "INR"}

    swapped = json.loads(
        mat_mod.apply_answer_mapping(
            json.dumps({"a": 1, "b": 2}),
            {"a": "b", "b": "a"},
        )
    )
    assert swapped == {"a": 2, "b": 1}


def test_open_for_designing_confines_read_root_for_media_inv1(tmp_path: Path) -> None:
    from fi.alk.harness.backends.files import file_tools
    from fi.alk.harness.design.session import open_for_designing

    docs_dir = tmp_path / "documents"
    png_bytes = _write_png(docs_dir / "secret_invoice.png", width=320, height=200)
    doc_record = DocumentRecord(
        id="doc-secret-1",
        name="secret_invoice.png",
        file="secret_invoice.png",
        sha256=hashlib.sha256(png_bytes).hexdigest(),
        size=len(png_bytes),
    )

    async def _approve(_q: str, _opts: list[dict[str, str]]) -> str:
        return "approve"

    # 1) synthetic_replace AND unset (None) MUST confine read_root to workspace in BOTH world and suite stages.
    for mode in ("synthetic_replace", None):
        for stage_name in ("world", "suite"):
            ws = tmp_path / f"ws_{mode or 'unset'}_{stage_name}"
            design = open_design(
                ws,
                name="inv1_media_env",
                requirements="Extract invoice totals.",
                modality="ocr_document",
                documents=[doc_record],
                personal_data_mode=mode,  # type: ignore[arg-type]
            )
            save_design(
                ws,
                design.model_copy(
                    update={
                        "stage": stage_name,
                        "proposal": Proposal(
                            one_liner="OCR env",
                            summary="Invoice OCR",
                            modality="ocr_document",
                            use_cases=["Invoices"],
                        ),
                    }
                ),
            )
            stage, dtools = open_for_designing(
                ws,
                approve=_approve,
                postgres_dsn=lambda: "postgresql://unused@localhost/unused",
                output=ws / "out",
                view_proof=SimpleNamespace(scenario=lambda *_a, **_kw: "", definitions=lambda: []),
            )
            try:
                assert stage.spec.read_root == str(ws)
                for worker in stage.spec.workers.values():
                    assert worker.read_root == str(ws)
                # Verify Read tool actually refuses reading /work/documents/secret_invoice.png!
                tools_by_name = {
                    spec.name: spec
                    for spec in file_tools(str(ws), read_root=stage.spec.read_root)
                }
                read_res = asyncio.run(
                    tools_by_name["Read"].handler({"file_path": str(docs_dir / "secret_invoice.png")})
                )
                assert read_res.get("is_error") is True
            finally:
                dtools.world.close()

    # 2) Even when design.documents is empty, staged media in sibling documents/ still confines read_root!
    ws_sibling = tmp_path / "ws_sibling_docs"
    open_design(
        ws_sibling,
        name="sibling_media_env",
        requirements="Extract invoice totals.",
        modality="ocr_document",
        documents=[],
        personal_data_mode="synthetic_replace",
    )
    stage_sib, dtools_sib = open_for_designing(
        ws_sibling,
        approve=_approve,
        postgres_dsn=lambda: "postgresql://unused@localhost/unused",
        output=ws_sibling / "out",
        view_proof=SimpleNamespace(scenario=lambda *_a, **_kw: "", definitions=lambda: []),
    )
    try:
        assert stage_sib.spec.read_root == str(ws_sibling)
    finally:
        dtools_sib.world.close()

    # 3) personal_data_mode="none" does not force read_root confinement.
    ws_none = tmp_path / "ws_mode_none"
    open_design(
        ws_none,
        name="none_media_env",
        requirements="Extract invoice totals.",
        modality="ocr_document",
        documents=[doc_record],
        personal_data_mode="none",
    )
    stage_none, dtools_none = open_for_designing(
        ws_none,
        approve=_approve,
        postgres_dsn=lambda: "postgresql://unused@localhost/unused",
        output=ws_none / "out",
        view_proof=SimpleNamespace(scenario=lambda *_a, **_kw: "", definitions=lambda: []),
    )
    try:
        assert stage_none.spec.read_root is None
    finally:
        dtools_none.world.close()


def test_inspect_sample_never_opens_pil_in_control_process_and_handles_m4a(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    docs_dir = tmp_path / "documents"
    png_bytes = _write_png(docs_dir / "sandbox_only.png", width=640, height=480, noise_sigma=12.0)
    m4a_path = docs_dir / "voice_note.m4a"
    m4a_path.write_bytes(b"\x00\x00\x00\x18ftypM4A \x00\x00\x00\x00fake-m4a")

    png_record = DocumentRecord(
        id="doc-png-sbx",
        name="sandbox_only.png",
        file="sandbox_only.png",
        sha256=hashlib.sha256(png_bytes).hexdigest(),
        size=len(png_bytes),
    )
    m4a_record = DocumentRecord(
        id="doc-m4a-1",
        name="voice_note.m4a",
        file="voice_note.m4a",
        sha256=hashlib.sha256(m4a_path.read_bytes()).hexdigest(),
        size=m4a_path.stat().st_size,
    )

    # 1) Block PIL.Image.open in the control process: inspect_sample MUST decode in sandboxed child!
    def _forbid_pil(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("PIL.Image.open must NOT run in the control process")

    monkeypatch.setattr(Image, "open", _forbid_pil)

    ws = tmp_path / "ws_sbx_inspect"
    tools, world = _make_tools(
        ws,
        modality="ocr_document",
        documents=[png_record],
        documents_dir=docs_dir,
        personal_data_mode="synthetic_replace",
    )
    try:
        res = asyncio.run(tools.inspect_sample({"name": "sandbox_only.png"}))
        assert not res.get("is_error"), res
        payload = _parse_tool(res)
        assert payload["width"] == 640
        assert payload["height"] == 480
        assert payload["recommended_scan_profile"] in (
            "phone_photo",
            "office_scan",
            "fax",
            "clean",
            "thermal_faded",
        )
    finally:
        world.close()

    # 2) .m4a sample MUST NEVER be sent as unsupported format="m4a" to input_audio.
    seen_audio_formats: list[str] = []

    def _capture_asr(messages: list[dict[str, Any]], _model: str) -> dict[str, Any]:
        for msg in messages:
            if isinstance(msg.get("content"), list):
                for part in msg["content"]:
                    if isinstance(part, dict) and part.get("type") == "input_audio":
                        seen_audio_formats.append(str(part["input_audio"].get("format")))
        return {"language": "en", "redacted_transcript": "ok"}

    ws_m4a = tmp_path / "ws_m4a_inspect"
    tools_m4a, world_m4a = _make_tools(
        ws_m4a,
        name="m4a_speech_env",
        modality="speech_asr",
        documents=[m4a_record],
        documents_dir=docs_dir,
        personal_data_mode="none",
        vision_evaluator=_capture_asr,
    )
    try:
        res_m4a = asyncio.run(
            tools_m4a.inspect_sample({"name": "voice_note.m4a", "include_transcript": True})
        )
        assert not res_m4a.get("is_error"), res_m4a
        p_m4a = _parse_tool(res_m4a)
        assert "m4a" not in seen_audio_formats
        assert p_m4a["media_type"] == "audio"
        assert p_m4a["inspection_mode"] == "local_metadata_fallback"
        assert "m4a" in (p_m4a.get("fallback_reason") or "").lower()
    finally:
        world_m4a.close()

    # 3) hosted._parse_sample_documents records .documents-dir for .m4a without failing parse.
    ws_hosted = tmp_path / "ws_hosted_m4a"
    ws_hosted.mkdir()
    m4a_only_dir = tmp_path / "m4a_only_docs"
    m4a_only_dir.mkdir()
    (m4a_only_dir / "note.m4a").write_bytes(b"\x00\x00\x00\x18ftypM4A ")
    parsed = hosted_mod._parse_sample_documents(m4a_only_dir, ws_hosted)
    assert parsed == []
    assert (parsed_root(ws_hosted) / ".documents-dir").is_file()
