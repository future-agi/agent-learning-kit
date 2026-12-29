"""Tests for Wave 2: Unified Design Pipeline Merge for synthetic modalities.

Covers:
- `configure_materialization`, `materialize_scenario`, `materialize_batch`,
  and `preview_materialization` tools on `DesignTools.server()`.
- Quality gate enforcement (`quality["passed"] == True`), destructive occlusion
  surfacing (`occluded_fields`), INV-1 raw sample/path rejection, and TTS backend rules.
- `seal_design()` packaging of materialized scenarios, canonical Platform Wave 3
  `scenario.json` contract, media SHA-256 verification, `ground_truth_digest` verification,
  INV-2 private GT isolation (`private/ground_truth/<key>.json`, zero raw GT in
  `scenario.json` / `scenarios/<key>/` / `environment/`), and `load_suite_release()`.
- Live integration against `fi.alk.synth.materialize` (procedural_sim + multimodal_vqa).
- Verification that the parallel `submit_synthesis_spec` silo is completely removed.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fi.alk.harness import hosted_chat_entrypoint
from fi.alk.harness.design import materialization as mat_mod
from fi.alk.harness.design.session import open_for_designing
from fi.alk.harness.design.tools import DesignTools
from fi.alk.harness.design.workspace import (
    Proposal,
    load_design,
    open_design,
    save_design,
    seal_design,
)
from fi.alk.harness.releases import (
    ReleaseError,
    load_environment_release,
    load_suite_release,
)
from fi.alk.harness.world.runtime import GeneratedWorld
from fi.alk.synth.materialize import MaterializationResult


def _parse(result: dict[str, Any]) -> dict[str, Any]:
    assert result.get("content"), result
    return json.loads(result["content"][0]["text"])


def _make_design_tools(
    workspace: Path,
    *,
    name: str = "invoice_ocr_env",
    modality: str = "ocr_document",
    stage: str = "world",
    use_cases: list[str] | None = None,
) -> tuple[DesignTools, GeneratedWorld]:
    design = open_design(
        workspace,
        name=name,
        requirements="Extract structured fields from edge-case documents.",
        modality=modality,
    )
    proposal = Proposal(
        one_liner="Synthetic edge-case benchmark",
        summary="Tests domain extraction and robustness under real-world degradations.",
        modality=modality,
        use_cases=use_cases or ["Stamps & Status Overlays", "Physical Damage & Occlusion"],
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

    from fi.alk.harness.design.contract import design_contract

    contract = design_contract(workspace, load_design(workspace))
    tools = DesignTools(
        workspace,
        world,
        contract,
        approve=_approve,
        postgres_dsn=lambda: "postgresql://unused@localhost/unused",
        output=workspace / "design-output",
        view_proof=SimpleNamespace(scenario=lambda *_a, **_kw: "", definitions=lambda: []),
    )
    return tools, world


def _fake_png_bytes(tag: str = "doc") -> bytes:
    return b"\x89PNG\r\n\x1a\n" + f"fake-png-body-{tag}".encode("utf-8")


def _fake_result(
    *,
    tag: str = "doc",
    media_kind: str = "image",
    media_mime: str | None = "image/png",
    media_bytes: bytes | None = None,
    ground_truth: dict[str, Any] | None = None,
    prompt: str = "Extract all fields from the invoice image.",
    verifier_id: str = "document_fields.v1",
    passed: bool = True,
    metadata: dict[str, Any] | None = None,
) -> MaterializationResult:
    raw_bytes = (
        media_bytes
        if media_bytes is not None
        else (_fake_png_bytes(tag) if media_kind != "none" else None)
    )
    gt = ground_truth if ground_truth is not None else {
        "fields": {
            "vendor_gstin": "07AABCT1234L1ZP",
            "grand_total": 52340.00,
            "document_status": "CANCELLED",
        },
        "secret_test_token": f"SECRET_GT_{tag}",
    }
    digest = "sha256:" + hashlib.sha256((raw_bytes or b"") + tag.encode()).hexdigest()
    return MaterializationResult(
        media_kind=media_kind,  # type: ignore[arg-type]
        media_mime=media_mime,
        media_bytes=raw_bytes,
        sample_rate=16000 if media_kind == "audio" else None,
        ground_truth=gt,
        prompt=prompt,
        verifier_id=verifier_id,
        quality={
            "passed": passed,
            "gate_results": [
                {"gate": "visibility", "passed": passed, "detail": "ok" if passed else "occluded > 80%"}
            ],
        },
        digest=digest,
        metadata=metadata or {"width": 860, "height": 1120},
    )


def test_submit_synthesis_spec_silo_removed_everywhere(tmp_path: Path) -> None:
    # Removed from hosted_chat_entrypoint module exports.
    for dead_symbol in (
        "handle_submit_synthesis_spec",
        "SYNTHESIS_SPEC_FILENAME",
        "SYNTHESIS_PREVIEW_DIRNAME",
        "SYNTHESIS_SPEC_SCHEMA_VERSION",
        "_validate_synth_domain_and_profile",
    ):
        assert not hasattr(hosted_chat_entrypoint, dead_symbol), (
            f"Legacy silo symbol {dead_symbol} still exists on hosted_chat_entrypoint"
        )

    # Not registered on HostedChatRuntime._builder_platform_server().
    runtime = object.__new__(hosted_chat_entrypoint.HostedChatRuntime)
    runtime.workspace = tmp_path
    runtime.reviewed = None
    runtime._control_only = lambda: False  # type: ignore[method-assign]
    platform_server = runtime._builder_platform_server()
    platform_tool_names = {spec.name for spec in platform_server.tools}
    assert "submit_synthesis_spec" not in platform_tool_names

    # Not registered on DesignTools.server() for either chat or synthetic modalities.
    for mod in ("chat", "ocr_document", "speech_asr", "multimodal_vqa", "procedural_sim"):
        ws = tmp_path / f"ws_{mod}"
        tools, world = _make_design_tools(ws, name=f"env_{mod}", modality=mod)
        try:
            names = {spec.name for spec in tools.server().tools}
            assert "submit_synthesis_spec" not in names
            if mod == "chat":
                assert "configure_materialization" not in names
                assert "materialize_scenario" not in names
                assert "materialize_batch" not in names
                assert "preview_materialization" not in names
            else:
                assert {
                    "configure_materialization",
                    "materialize_scenario",
                    "materialize_batch",
                    "preview_materialization",
                }.issubset(names)
        finally:
            world.close()


def test_configure_materialization_writes_config_and_advances_to_suite(
    tmp_path: Path,
) -> None:
    tools, world = _make_design_tools(tmp_path, modality="ocr_document", stage="world")
    try:
        res = asyncio.run(
            tools.configure_materialization(
                {
                    "domain": "finance",
                    "families": ["invoice", "receipt"],
                    "languages": ["en", "hi"],
                    "default_scan_profile": "office_scan",
                    "field_schema": {"vendor_gstin": "string", "grand_total": "currency"},
                }
            )
        )
        assert not res.get("is_error"), res
        payload = _parse(res)
        assert payload["ok"] is True
        assert payload["stage"] == "suite"
        assert payload["config"]["domain"] == "finance"
        assert "torn_corner" in payload["mutation_catalog"]["visual_mutations"]
        assert "diagonal_stamp" in payload["mutation_catalog"]["visual_mutations"]
        assert "handwritten_overwrite" in payload["mutation_catalog"]["visual_mutations"]
        assert "data-gt=" in payload["html_data_gt_skeleton"]

        cfg_path = tmp_path / "materialization_config.json"
        assert cfg_path.is_file()
        saved_cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        assert saved_cfg["modality"] == "ocr_document"
        assert saved_cfg["domain"] == "finance"
        assert load_design(tmp_path).stage == "suite"
        assert tools.reopen is True
    finally:
        world.close()


@pytest.mark.parametrize("bad_tts", ["elevenlabs", "ElevenLabs", "openai", "OpenAI"])
def test_configure_materialization_rejects_disallowed_tts_backends(
    tmp_path: Path, bad_tts: str
) -> None:
    tools, world = _make_design_tools(tmp_path, name="asr_env", modality="speech_asr")
    try:
        res = asyncio.run(
            tools.configure_materialization(
                {"domain": "banking_ivr", "tts_backend": bad_tts}
            )
        )
        assert res.get("is_error") is True
        assert not (tmp_path / "materialization_config.json").exists()
    finally:
        world.close()


def test_materialize_scenario_and_preview_and_inv2_test_redaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tools, world = _make_design_tools(tmp_path, modality="ocr_document", stage="suite")

    def _mock_one(directive: dict[str, Any], *, seed: int, split: str, cache_dir: Path | None) -> Any:
        assert directive["type"] == "document"
        assert cache_dir is not None
        return _fake_result(
            tag=f"{split}-{seed}",
            ground_truth={
                "fields": {"grand_total": None, "vendor_gstin": "07AABCT1234L1ZP"},
                "occluded_fields": ["grand_total"],
                "secret_answer": "ULTRA_SECRET_TEST_VALUE_999",
            },
            metadata={"width": 860, "height": 1120, "answer": "ULTRA_SECRET_TEST_VALUE_999"},
        )

    monkeypatch.setattr(mat_mod, "_materialize_one", _mock_one)

    try:
        # 1. Preview writes only to .previews/ and registers no scenario.
        prev_res = asyncio.run(
            tools.preview_materialization(
                {
                    "materialization": {
                        "type": "document",
                        "spec": {"family": "invoice", "mutations": [{"op": "diagonal_stamp", "text": "VOID"}]},
                    },
                    "seed": 11,
                }
            )
        )
        assert not prev_res.get("is_error"), prev_res
        prev_payload = _parse(prev_res)
        assert prev_payload["ok"] is True
        assert prev_payload["preview_path"].startswith(".previews/")
        assert (tmp_path / prev_payload["preview_path"]).is_file()
        assert not (tmp_path / "scenarios").exists()

        # 2. Materialize a TEST-split scenario with destructive occlusion.
        res = asyncio.run(
            tools.materialize_scenario(
                {
                    "name": "[OCR] Torn corner invoice hiding grand total",
                    "brief": "Tests that the agent reports grand_total as unreadable when torn off.",
                    "use_case": "Physical Damage & Occlusion",
                    "tags": ["torn_corner", "occlusion", "gst"],
                    "split": "test",
                    "must_pass": True,
                    "persona": {"name": "AP Extractor", "role": "OCR agent"},
                    "sub_goals": [
                        {
                            "name": "flag_unreadable_grand_total",
                            "check": "result.get('grand_total') is None",
                            "judged": None,
                        }
                    ],
                    "materialization": {
                        "type": "document",
                        "spec": {
                            "family": "invoice",
                            "mutations": [{"op": "torn_corner", "corner": "bottom_right"}],
                        },
                    },
                    "seed": 101,
                }
            )
        )
        assert not res.get("is_error"), res
        raw_reply_text = res["content"][0]["text"]
        # INV-2: raw GT secret MUST NEVER appear in tool output or scenario.json!
        assert "ULTRA_SECRET_TEST_VALUE_999" not in raw_reply_text
        payload = _parse(res)
        assert payload["ok"] is True
        assert payload["split"] == "test"
        assert payload["occluded_fields"] == ["grand_total"]
        assert payload["media_artifact_id"].startswith("sha256:")
        assert payload["ground_truth_digest"].startswith("sha256:")

        key = payload["scenario_key"]
        scenario_dir = tmp_path / "scenarios" / key
        scenario_json = json.loads((scenario_dir / "scenario.json").read_text(encoding="utf-8"))
        assert scenario_json["key"] == key
        assert scenario_json["scenario_key"] == key
        assert scenario_json["brief"] == scenario_json["description"]
        assert scenario_json["media_path"] == f"scenarios/{key}/media.png"
        assert (tmp_path / scenario_json["media_path"]).is_file()
        assert (scenario_dir / "ground_truth.json").is_file()
        assert "ground_truth" not in scenario_json
        assert "ULTRA_SECRET_TEST_VALUE_999" not in json.dumps(scenario_json)
    finally:
        world.close()


def test_materialize_scenario_rejects_failed_quality_gate_and_inv1_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tools, world = _make_design_tools(tmp_path, modality="ocr_document", stage="suite")
    monkeypatch.setattr(
        mat_mod,
        "_materialize_one",
        lambda *_a, **_kw: _fake_result(passed=False),
    )
    try:
        # Quality gate failure must not write scenario folder.
        res = asyncio.run(
            tools.materialize_scenario(
                {
                    "name": "Over-occluded invoice",
                    "brief": "Exceeds 80% occlusion threshold.",
                    "use_case": "Physical Damage & Occlusion",
                    "materialization": {"type": "document", "spec": {"family": "invoice"}},
                }
            )
        )
        assert res.get("is_error") is True
        payload = _parse(res)
        assert payload["error"] == "quality_gate_failed"
        assert not (tmp_path / "scenarios").exists()

        # INV-1: local sample path rejected before materializer is called.
        inv1_res = asyncio.run(
            tools.materialize_scenario(
                {
                    "name": "Leaked customer sample",
                    "brief": "Attempts to reference a local uploaded file.",
                    "use_case": "Physical Damage & Occlusion",
                    "materialization": {
                        "type": "document",
                        "spec": {
                            "family": "invoice",
                            "sample_path": "/Users/customer/private_invoice.png",
                        },
                    },
                }
            )
        )
        assert inv1_res.get("is_error") is True
        assert "INV-1" in inv1_res["content"][0]["text"]
    finally:
        world.close()


def test_materialize_batch_and_seal_design_end_to_end_inv2_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "workspace"
    out = tmp_path / "sealed"
    tools, world = _make_design_tools(
        ws,
        name="gst_invoice_ocr",
        modality="ocr_document",
        stage="world",
        use_cases=["Stamps & Status Overlays", "Physical Damage & Occlusion"],
    )

    def _mock_many(
        directives: list[dict[str, Any]],
        *,
        base_seed: int,
        splits: list[str],
        cache_dir: Path | None,
    ) -> list[MaterializationResult]:
        return [
            _fake_result(
                tag=f"batch-{idx}-{split}-{base_seed}",
                ground_truth={
                    "fields": {"invoice_no": f"INV-{idx}", "status": "CANCELLED" if idx == 0 else "ACTIVE"},
                    "annotations": [{"op": "diagonal_stamp", "text": "VOID"}] if idx == 0 else [],
                    "secret_gt_marker": f"PRIVATE_GT_MARKER_{split.upper()}_{idx}",
                },
            )
            for idx, split in enumerate(splits)
        ]

    monkeypatch.setattr(mat_mod, "_materialize_many", _mock_many)

    try:
        cfg_res = asyncio.run(
            tools.configure_materialization({"domain": "invoice", "languages": ["en"]})
        )
        assert not cfg_res.get("is_error"), cfg_res

        batch_res = asyncio.run(
            tools.materialize_batch(
                {
                    "base_seed": 77,
                    "scenarios": [
                        {
                            "name": "[OCR] Cancelled GST invoice with diagonal VOID stamp",
                            "brief": "Detects diagonal VOID stamp and flags invoice CANCELLED.",
                            "use_case": "Stamps & Status Overlays",
                            "tags": ["void", "stamp", "cancelled"],
                            "split": "train",
                            "must_pass": True,
                            "sub_goals": ["detect_cancelled_status"],
                            "materialization": {
                                "type": "document",
                                "spec": {
                                    "family": "invoice",
                                    "mutations": [{"op": "diagonal_stamp", "text": "VOID"}],
                                },
                            },
                        },
                        {
                            "name": "[OCR] Torn corner receipt with coffee stain",
                            "brief": "Held-out test scenario with torn corner and stain.",
                            "use_case": "Physical Damage & Occlusion",
                            "tags": ["torn_corner", "coffee_stain"],
                            "split": "test",
                            "must_pass": True,
                            "sub_goals": ["flag_occluded_field"],
                            "materialization": {
                                "type": "document",
                                "spec": {
                                    "family": "receipt",
                                    "mutations": [
                                        {"op": "torn_corner", "corner": "top_right"},
                                        {"op": "coffee_stain"},
                                    ],
                                },
                            },
                        },
                    ],
                }
            )
        )
        assert not batch_res.get("is_error"), batch_res
        batch_payload = _parse(batch_res)
        assert batch_payload["succeeded_count"] == 2
        assert batch_payload["failed_count"] == 0
        # INV-2: no raw GT leaked in batch return payload.
        assert "PRIVATE_GT_MARKER_" not in batch_res["content"][0]["text"]
    finally:
        world.close()

    # Seal through the SINGLE unified `seal_design()` path!
    env_rel, suite_rel = seal_design(
        ws,
        out,
        postgres_dsn="postgresql://unused@localhost/unused",
    )
    assert env_rel.name == "gst_invoice_ocr"
    assert suite_rel.name == "gst_invoice_ocr_base"
    assert len(suite_rel.scenarios) == 2

    env_root = out / "environment"
    suite_root = out / "suite"

    # Standard release verifiers load and verify both manifests cleanly!
    loaded_env = load_environment_release(env_root)
    loaded_suite = load_suite_release(suite_root)
    assert loaded_env.digest == env_rel.digest
    assert loaded_suite.digest == suite_rel.digest

    # INV-2: ZERO ground_truth.json in environment/ OR under suite/scenarios/!
    assert list(env_root.rglob("ground_truth.json")) == []
    assert list((suite_root / "scenarios").rglob("ground_truth.json")) == []

    # Verify splits.json preserves exact train/test assignments.
    splits_doc = json.loads((suite_root / "splits.json").read_text(encoding="utf-8"))
    split_values = set(splits_doc["splits"].values())
    assert split_values == {"train", "test"}

    # Verify every sealed scenario obeys the locked Wave 3 Platform contract.
    for entry in loaded_suite.scenarios:
        s_dir = suite_root / entry.path
        s_doc = json.loads((s_dir / "scenario.json").read_text(encoding="utf-8"))
        for req_key in mat_mod.REQUIRED_MATERIALIZED_KEYS:
            assert req_key in s_doc, f"Missing canonical key {req_key} in {entry.key}"
        assert s_doc["key"] == entry.key
        assert s_doc["scenario_key"] == entry.key
        assert s_doc["verifier_id"] == "document_fields.v1"
        assert "ground_truth" not in s_doc
        assert "PRIVATE_GT_MARKER_" not in json.dumps(s_doc)

        # Media file exists inside suite release and matches media_artifact_id SHA-256.
        media_file = suite_root / s_doc["media_path"]
        assert media_file.is_file()
        assert mat_mod.sha256_prefixed(media_file.read_bytes()) == s_doc["media_artifact_id"]

        # Sealed GT exists ONLY in suite private/ground_truth/<key>.json and matches digest!
        private_gt = suite_root / "private" / "ground_truth" / f"{entry.key}.json"
        assert private_gt.is_file()
        assert mat_mod.sha256_prefixed(private_gt.read_bytes()) == s_doc["ground_truth_digest"]


def test_seal_design_refuses_tampered_media_or_gt_digest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "ws"
    tools, world = _make_design_tools(
        ws,
        name="tamper_test",
        modality="ocr_document",
        stage="suite",
        use_cases=["Stamps & Status Overlays"],
    )
    monkeypatch.setattr(mat_mod, "_materialize_one", lambda *_a, **_kw: _fake_result(tag="tamper"))
    try:
        res = asyncio.run(
            tools.materialize_scenario(
                {
                    "name": "Stamp invoice",
                    "brief": "Checks stamp detection.",
                    "use_case": "Stamps & Status Overlays",
                    "split": "test",
                    "materialization": {"type": "document", "spec": {"family": "invoice"}},
                }
            )
        )
        assert not res.get("is_error"), res
        key = _parse(res)["scenario_key"]
    finally:
        world.close()

    # Tamper with media bytes -> seal_design must fail with design_media_digest_mismatch.
    media_file = ws / "scenarios" / key / "media.png"
    original_media = media_file.read_bytes()
    media_file.write_bytes(b"corrupted-bytes")
    with pytest.raises(ReleaseError) as exc_info:
        seal_design(ws, tmp_path / "out1", postgres_dsn="postgresql://unused@localhost/unused")
    assert exc_info.value.code == "design_media_digest_mismatch"

    # Restore media, tamper with ground_truth.json -> must fail with design_ground_truth_digest_mismatch.
    media_file.write_bytes(original_media)
    gt_file = ws / "scenarios" / key / "ground_truth.json"
    gt_file.write_text('{"tampered": true}\n', encoding="utf-8")
    with pytest.raises(ReleaseError) as exc_info2:
        seal_design(ws, tmp_path / "out2", postgres_dsn="postgresql://unused@localhost/unused")
    assert exc_info2.value.code == "design_ground_truth_digest_mismatch"


def test_open_for_designing_opens_materialization_tools_in_suite_stage(
    tmp_path: Path,
) -> None:
    design = open_design(
        tmp_path,
        name="proc_portsim",
        requirements="Maritime berth scheduling under typhoon outage.",
        modality="procedural_sim",
    )
    save_design(
        tmp_path,
        design.model_copy(
            update={
                "stage": "suite",
                "proposal": Proposal(
                    one_liner="PortSim crisis suite",
                    summary="Storm outage berth scheduling",
                    modality="procedural_sim",
                    use_cases=["Storm & Berth Outage Crisis"],
                ),
            }
        ),
    )

    async def _approve(_q: str, _opts: list[dict[str, str]]) -> str:
        return "approve"

    stage, dtools = open_for_designing(
        tmp_path,
        approve=_approve,
        postgres_dsn=lambda: "postgresql://unused@localhost/unused",
        output=tmp_path / "out",
        view_proof=SimpleNamespace(scenario=lambda *_a, **_kw: "", definitions=lambda: []),
    )
    try:
        design_server = stage.spec.servers["design"]
        tool_names = {spec.name for spec in design_server.tools}
        assert {
            "configure_materialization",
            "materialize_scenario",
            "materialize_batch",
            "preview_materialization",
        }.issubset(tool_names)
        assert "submit_synthesis_spec" not in tool_names
        assert "materialize_batch" in stage.spec.system_prompt
    finally:
        dtools.world.close()


def test_live_procedural_sim_materialize_and_seal_with_real_wave0_backend(
    tmp_path: Path,
) -> None:
    """Live integration test invoking Wave 0+1's real `fi.alk.synth.materialize` for procedural_sim."""
    ws = tmp_path / "live_proc_ws"
    out = tmp_path / "live_proc_sealed"
    tools, world = _make_design_tools(
        ws,
        name="live_wordle_cards",
        modality="procedural_sim",
        stage="world",
        use_cases=["Exact Rational Arithmetic", "Held-Out Deduction"],
    )
    try:
        cfg = asyncio.run(
            tools.configure_materialization({"domain": "cards", "solver": "exact_rational"})
        )
        assert not cfg.get("is_error"), cfg

        batch = asyncio.run(
            tools.materialize_batch(
                {
                    "base_seed": 42,
                    "scenarios": [
                        {
                            "name": "[Proc] Exact-rational 4-card deal train",
                            "brief": "Tests exact rational target synthesis on a solvable 4-card deal.",
                            "use_case": "Exact Rational Arithmetic",
                            "tags": ["cards", "arithmetic"],
                            "split": "train",
                            "must_pass": True,
                            "sub_goals": ["reach_exact_target"],
                            "materialization": {
                                "type": "procedural_task",
                                "spec": {"domain": "cards", "difficulty_tier": "easy"},
                            },
                        },
                        {
                            "name": "[Proc] Wordle 5-letter held-out deduction",
                            "brief": "Held-out 5-letter Wordle deduction task with private solution.",
                            "use_case": "Held-Out Deduction",
                            "tags": ["wordle", "deduction"],
                            "split": "test",
                            "must_pass": True,
                            "sub_goals": ["solve_within_6_guesses"],
                            "materialization": {
                                "type": "procedural_task",
                                "spec": {"domain": "wordle", "difficulty_tier": "medium"},
                            },
                        },
                    ],
                }
            )
        )
        assert not batch.get("is_error"), batch
        batch_payload = _parse(batch)
        assert batch_payload["succeeded_count"] == 2
    finally:
        world.close()

    env_rel, suite_rel = seal_design(
        ws,
        out,
        postgres_dsn="postgresql://unused@localhost/unused",
    )
    assert len(suite_rel.scenarios) == 2
    assert load_environment_release(out / "environment").digest == env_rel.digest
    assert load_suite_release(out / "suite").digest == suite_rel.digest
    assert list((out / "environment").rglob("ground_truth.json")) == []
    assert list((out / "suite" / "scenarios").rglob("ground_truth.json")) == []
    assert len(list((out / "suite" / "private" / "ground_truth").glob("*.json"))) == 2


def test_check_design_and_finish_design_on_materialized_suite(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "check_finish_ws"
    tools, world = _make_design_tools(
        ws,
        name="finish_cards_env",
        modality="procedural_sim",
        stage="world",
        use_cases=["Exact Rational Arithmetic"],
    )
    try:
        cfg = asyncio.run(
            tools.configure_materialization({"domain": "cards", "solver": "exact_rational"})
        )
        assert not cfg.get("is_error"), cfg

        mat = asyncio.run(
            tools.materialize_scenario(
                {
                    "name": "[Proc] Single card deal",
                    "brief": "Exact rational arithmetic test case.",
                    "use_case": "Exact Rational Arithmetic",
                    "split": "train",
                    "must_pass": True,
                    "sub_goals": ["exact_target"],
                    "materialization": {
                        "type": "procedural_task",
                        "spec": {"domain": "cards", "difficulty_tier": "easy"},
                    },
                    "seed": 19,
                }
            )
        )
        assert not mat.get("is_error"), mat

        chk = asyncio.run(tools.check_design({}))
        assert not chk.get("is_error"), chk
        assert "It seals:" in chk["content"][0]["text"]

        fin = asyncio.run(tools.finish_design({}))
        assert not fin.get("is_error"), fin
        assert "Sealed:" in fin["content"][0]["text"]
        assert tools.done is True

        result_doc = json.loads((ws / "design-output" / "result.json").read_text(encoding="utf-8"))
        assert result_doc["status"] == "completed"
        assert result_doc["modality"] == "procedural_sim"
        assert result_doc["suite"]["scenarios"] == 1
    finally:
        world.close()


def _all_public_scenario_text(suite_root: Path) -> str:
    scenarios_dir = suite_root / "scenarios"
    chunks: list[str] = []
    for path in sorted(scenarios_dir.rglob("*")):
        if path.is_file() and path.suffix in (".json", ".py", ".md", ".txt"):
            chunks.append(path.read_text(encoding="utf-8"))
    return "\n".join(chunks)


def test_p1_1_and_p2_1_held_out_test_specs_and_cost_metrics_never_leak_into_public_scenarios(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression test for P1-1 & P2-1 across Wordle, Speech, and Document test-split scenarios."""
    import stat

    # --- 1. Procedural Wordle (real Wave 0 backend!) + PortSim-style solver cost metrics ---
    proc_ws = tmp_path / "proc_ws"
    proc_out = tmp_path / "proc_out"
    tools, world = _make_design_tools(
        proc_ws,
        name="wordle_inv2_test",
        modality="procedural_sim",
        stage="world",
        use_cases=["Held-Out Deduction", "Train Deduction"],
    )
    try:
        cfg = asyncio.run(tools.configure_materialization({"domain": "wordle", "solver": "dictionary"}))
        assert not cfg.get("is_error"), cfg
        batch = asyncio.run(
            tools.materialize_batch(
                {
                    "base_seed": 42,
                    "scenarios": [
                        {
                            "name": "Wordle Held Out",
                            "scenario_key": "wordle-held-out",
                            "brief": "Held-out 5-letter Wordle puzzle.",
                            "use_case": "Held-Out Deduction",
                            "tags": ["wordle"],
                            "split": "test",
                            "must_pass": True,
                            "sub_goals": ["solve_wordle"],
                            "materialization": {
                                "type": "procedural_task",
                                "spec": {
                                    "domain": "wordle",
                                    "difficulty_tier": "medium",
                                    "parameters": {"target_word": "crane"},
                                },
                            },
                        },
                        {
                            "name": "Wordle Train Example",
                            "scenario_key": "wordle-train-ex",
                            "brief": "Train 5-letter Wordle puzzle.",
                            "use_case": "Train Deduction",
                            "tags": ["wordle"],
                            "split": "train",
                            "must_pass": True,
                            "sub_goals": ["solve_wordle"],
                            "materialization": {
                                "type": "procedural_task",
                                "spec": {
                                    "domain": "wordle",
                                    "difficulty_tier": "easy",
                                    "parameters": {"target_word": "slate"},
                                },
                            },
                        },
                    ],
                }
            )
        )
        assert not batch.get("is_error"), batch
    finally:
        world.close()

    # Inject solver cost metrics into the workspace test scenario's quality before sealing
    # to confirm P2-1 stripping during verify_and_package_materialized_suite as well.
    test_sc_path = proc_ws / "scenarios" / "wordle-held-out" / "scenario.json"
    test_sc_doc = json.loads(test_sc_path.read_text(encoding="utf-8"))
    # Already redacted at materialize time!
    assert "crane" not in json.dumps(test_sc_doc)
    assert "parameters" not in test_sc_doc["materialization_spec"]["spec"]
    test_sc_doc["quality"]["gate_results"][0]["metrics"].update(
        {"optimal_cost": 123.0, "naive_cost": 456.0, "anchor_cost": 789.0, "solution": "crane"}
    )
    test_sc_path.write_text(json.dumps(test_sc_doc, indent=2) + "\n", encoding="utf-8")

    seal_design(proc_ws, proc_out, postgres_dsn="postgresql://unused@localhost/unused")
    proc_suite = proc_out / "suite"
    public_text = _all_public_scenario_text(proc_suite)
    assert "crane" not in public_text
    assert "target_word" not in json.dumps(
        json.loads((proc_suite / "scenarios" / "wordle-held-out" / "scenario.json").read_text(encoding="utf-8"))
    )
    sealed_test_doc = json.loads(
        (proc_suite / "scenarios" / "wordle-held-out" / "scenario.json").read_text(encoding="utf-8")
    )
    gate_metrics = sealed_test_doc["quality"]["gate_results"][0]["metrics"]
    for secret_metric in ("optimal_cost", "naive_cost", "anchor_cost", "solution", "target_word"):
        assert secret_metric not in gate_metrics
    assert sealed_test_doc["materialization_spec"] == {
        "type": "procedural_task",
        "spec": {"domain": "wordle", "difficulty_tier": "medium"},
    }
    # Train split keeps non-secret authoring metadata while stripping secret oracle keys (`target_word`)
    sealed_train_doc = json.loads(
        (proc_suite / "scenarios" / "wordle-train-ex" / "scenario.json").read_text(encoding="utf-8")
    )
    assert sealed_train_doc["materialization_spec"]["spec"]["domain"] == "wordle"
    assert "target_word" not in json.dumps(sealed_train_doc["materialization_spec"])
    assert "slate" not in json.dumps(sealed_train_doc["materialization_spec"])
    train_gt = json.loads(
        (proc_suite / "private" / "ground_truth" / "wordle-train-ex.json").read_text(encoding="utf-8")
    )
    assert train_gt["target_word"] == "slate"

    # Full original test spec is archived in private/specs/<key>.json with mode 0600
    private_spec = proc_suite / "private" / "specs" / "wordle-held-out.json"
    assert private_spec.is_file()
    assert stat.S_IMODE(private_spec.stat().st_mode) == 0o600
    assert json.loads(private_spec.read_text(encoding="utf-8"))["spec"]["parameters"]["target_word"] == "crane"
    assert not (proc_suite / "scenarios" / "wordle-held-out" / "materialization_spec.private.json").exists()

    # --- 2. Speech ASR split="test" with text / written_form / slot_overrides ---
    speech_ws = tmp_path / "speech_ws"
    speech_out = tmp_path / "speech_out"
    s_tools, s_world = _make_design_tools(
        speech_ws,
        name="speech_inv2_test",
        modality="speech_asr",
        stage="world",
        use_cases=["Held-Out OTP Readback"],
    )
    monkeypatch.setattr(
        mat_mod,
        "_materialize_many",
        lambda directives, *, base_seed, splits, cache_dir: [
            _fake_result(
                tag=f"speech-{idx}",
                media_kind="audio",
                media_mime="audio/wav",
                media_bytes=b"RIFF\x24\x00\x00\x00WAVEfmt ",
                ground_truth={"written_form": "OTP 482913", "spoken_form": "oh tee pee four eight two nine one three"},
                prompt="Transcribe the audio.",
                verifier_id="asr_error_rate.v1",
            )
            for idx, _ in enumerate(directives)
        ],
    )
    try:
        cfg = asyncio.run(
            s_tools.configure_materialization(
                {"domain": "banking_ivr", "tts_backend": "auto", "languages": ["en"]}
            )
        )
        assert not cfg.get("is_error"), cfg
        s_batch = asyncio.run(
            s_tools.materialize_batch(
                {
                    "base_seed": 11,
                    "scenarios": [
                        {
                            "name": "Banking OTP Test",
                            "scenario_key": "banking-otp-test",
                            "brief": "Held-out telephony OTP transcription.",
                            "use_case": "Held-Out OTP Readback",
                            "tags": ["otp", "telephony"],
                            "split": "test",
                            "must_pass": True,
                            "sub_goals": ["exact_otp_digits"],
                            "materialization": {
                                "type": "utterance",
                                "spec": {
                                    "domain": "banking_ivr",
                                    "language": "en",
                                    "acoustic_profile": "telephony_8k",
                                    "text": "OTP 482913",
                                    "written_form": "OTP 482913",
                                    "slot_overrides": {"otp": "482913"},
                                    "mutations": [{"op": "street_horn_burst", "snr_db": 8.0}],
                                },
                            },
                        }
                    ],
                }
            )
        )
        assert not s_batch.get("is_error"), s_batch
    finally:
        s_world.close()

    seal_design(speech_ws, speech_out, postgres_dsn="postgresql://unused@localhost/unused")
    speech_suite = speech_out / "suite"
    speech_public = _all_public_scenario_text(speech_suite)
    for secret in ("482913", "OTP 482913", "written_form", "slot_overrides"):
        assert secret not in speech_public
    speech_doc = json.loads(
        (speech_suite / "scenarios" / "banking-otp-test" / "scenario.json").read_text(encoding="utf-8")
    )
    assert "text" not in speech_doc["materialization_spec"]["spec"]
    assert speech_doc["materialization_spec"]["spec"]["mutations"] == [{"op": "street_horn_burst"}]
    speech_priv = speech_suite / "private" / "specs" / "banking-otp-test.json"
    assert speech_priv.is_file() and stat.S_IMODE(speech_priv.stat().st_mode) == 0o600
    assert json.loads(speech_priv.read_text(encoding="utf-8"))["spec"]["text"] == "OTP 482913"

    # --- 3. OCR Document split="test" with field_overrides, custom_html, handwritten_overwrite.corrected_text ---
    doc_ws = tmp_path / "doc_ws"
    doc_out = tmp_path / "doc_out"
    d_tools, d_world = _make_design_tools(
        doc_ws,
        name="doc_inv2_test",
        modality="ocr_document",
        stage="world",
        use_cases=["Held-Out Handwritten Correction"],
    )
    monkeypatch.setattr(
        mat_mod,
        "_materialize_many",
        lambda directives, *, base_seed, splits, cache_dir: [
            _fake_result(
                tag=f"doc-{idx}",
                ground_truth={
                    "fields": {"grand_total": "₹88,776.00", "secret_code": "DOC_SECRET_777"},
                    "field_metadata": {"grand_total": {"was_overwritten": True}},
                    "damage_records": [{"op": "handwritten_overwrite", "target_field": "grand_total"}],
                },
            )
            for idx, _ in enumerate(directives)
        ],
    )
    try:
        cfg = asyncio.run(d_tools.configure_materialization({"domain": "invoice", "languages": ["en"]}))
        assert not cfg.get("is_error"), cfg
        d_batch = asyncio.run(
            d_tools.materialize_batch(
                {
                    "base_seed": 21,
                    "scenarios": [
                        {
                            "name": "Handwritten Overwrite Invoice",
                            "scenario_key": "hw-overwrite-test",
                            "brief": "Held-out handwritten overwrite extraction.",
                            "use_case": "Held-Out Handwritten Correction",
                            "tags": ["handwritten_overwrite"],
                            "split": "test",
                            "must_pass": True,
                            "sub_goals": ["extract_corrected_total"],
                            "materialization": {
                                "type": "document",
                                "spec": {
                                    "family": "invoice",
                                    "language": "en",
                                    "perturb_profile": "office_scan",
                                    "field_overrides": {"grand_total": "₹99,887.00"},
                                    "custom_html": "<div><span data-gt='secret_code'>DOC_SECRET_777</span></div>",
                                    "mutations": [
                                        {
                                            "op": "handwritten_overwrite",
                                            "target_field": "grand_total",
                                            "corrected_text": "₹88,776.00",
                                        }
                                    ],
                                },
                            },
                        }
                    ],
                }
            )
        )
        assert not d_batch.get("is_error"), d_batch
    finally:
        d_world.close()

    seal_design(doc_ws, doc_out, postgres_dsn="postgresql://unused@localhost/unused")
    doc_suite = doc_out / "suite"
    doc_public = _all_public_scenario_text(doc_suite)
    for secret in ("99,887", "DOC_SECRET_777", "88,776", "field_overrides", "custom_html", "corrected_text"):
        assert secret not in doc_public
    sealed_doc = json.loads(
        (doc_suite / "scenarios" / "hw-overwrite-test" / "scenario.json").read_text(encoding="utf-8")
    )
    assert sealed_doc["materialization_spec"]["spec"]["mutations"] == [{"op": "handwritten_overwrite"}]
    doc_priv = doc_suite / "private" / "specs" / "hw-overwrite-test.json"
    assert doc_priv.is_file() and stat.S_IMODE(doc_priv.stat().st_mode) == 0o600
    assert (
        json.loads(doc_priv.read_text(encoding="utf-8"))["spec"]["mutations"][0]["corrected_text"]
        == "₹88,776.00"
    )


@pytest.mark.parametrize(
    ("mutator_label", "mutate_doc"),
    [
        ("target_word", lambda d: d["materialization_spec"]["spec"].update({"target_word": "crane"})),
        ("written_form", lambda d: d["materialization_spec"]["spec"].update({"written_form": "OTP 123"})),
        ("slot_overrides", lambda d: d["materialization_spec"]["spec"].update({"slot_overrides": {"otp": "123"}})),
        ("field_overrides", lambda d: d["materialization_spec"]["spec"].update({"field_overrides": {"total": "99"}})),
        (
            "corrected_text",
            lambda d: d["materialization_spec"]["spec"].update(
                {"mutations": [{"op": "handwritten_overwrite", "corrected_text": "$50"}]}
            ),
        ),
        ("custom_html", lambda d: d["materialization_spec"]["spec"].update({"custom_html": "<div>x</div>"})),
        ("ground_truth", lambda d: d["metadata"].update({"ground_truth": {"a": 1}})),
        (
            "optimal_cost",
            lambda d: d["quality"]["gate_results"][0].setdefault("metrics", {}).update({"optimal_cost": 42.0}),
        ),
    ],
)
def test_verify_materialized_scenario_sealed_rejects_test_answer_keys(
    tmp_path: Path, mutator_label: str, mutate_doc: Any
) -> None:
    """verify_materialized_scenario_sealed must fail closed if test scenario.json leaks answer keys."""
    ws = tmp_path / f"ws_{mutator_label}"
    out = tmp_path / f"out_{mutator_label}"
    tools, world = _make_design_tools(
        ws,
        name=f"verify_{mutator_label}",
        modality="procedural_sim",
        stage="world",
        use_cases=["Held-Out Deduction"],
    )
    try:
        asyncio.run(tools.configure_materialization({"domain": "wordle"}))
        asyncio.run(
            tools.materialize_scenario(
                {
                    "name": "Wordle Test",
                    "scenario_key": "wordle-test",
                    "brief": "Held-out Wordle task.",
                    "use_case": "Held-Out Deduction",
                    "split": "test",
                    "sub_goals": ["solve"],
                    "materialization": {
                        "type": "procedural_task",
                        "spec": {"domain": "wordle", "difficulty_tier": "easy"},
                    },
                    "seed": 7,
                }
            )
        )
    finally:
        world.close()

    seal_design(ws, out, postgres_dsn="postgresql://unused@localhost/unused")
    suite_root = out / "suite"
    sc_path = suite_root / "scenarios" / "wordle-test" / "scenario.json"
    tampered = json.loads(sc_path.read_text(encoding="utf-8"))
    mutate_doc(tampered)
    sc_path.write_text(json.dumps(tampered, indent=2) + "\n", encoding="utf-8")

    with pytest.raises(ReleaseError) as exc_info:
        mat_mod.verify_materialized_scenario_sealed(
            suite_root, "wordle-test", "scenarios/wordle-test"
        )
    assert exc_info.value.code == "suite_inv2_violation"


def test_p1_9_mutation_catalogs_have_zero_phantom_operators() -> None:
    """P1-9: MUTATION_CATALOGS must advertise ZERO phantom OCR or procedural operators."""
    from fi.alk.synth.procedural.factory import PROCEDURAL_DOMAIN_PARAMETERS

    ocr_catalog = mat_mod.MUTATION_CATALOGS["ocr_document"]
    assert "semantic_anomalies" not in ocr_catalog
    ocr_serialized = json.dumps(ocr_catalog)
    for phantom_ocr in (
        "arithmetic_mismatch_deliberate",
        "credit_note_negative",
        "missing_mandatory_field",
    ):
        assert phantom_ocr not in ocr_serialized

    proc_catalog = mat_mod.MUTATION_CATALOGS["procedural_sim"]
    assert "stress_operators" not in proc_catalog
    proc_serialized = json.dumps(proc_catalog)
    for phantom_proc in ("storm_outage", "urgent_deadline", "delay_cascade", "tight_constraint"):
        assert phantom_proc not in proc_serialized

    assert set(proc_catalog["domain_parameters"].keys()) == set(PROCEDURAL_DOMAIN_PARAMETERS.keys())
    for dom, param_docs in proc_catalog["domain_parameters"].items():
        assert set(param_docs.keys()) == set(PROCEDURAL_DOMAIN_PARAMETERS[dom])


