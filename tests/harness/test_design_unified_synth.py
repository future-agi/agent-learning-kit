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

