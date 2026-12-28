"""Tests for top-level prompt/passes_when promotion, UI prompt honoring, and prompt diversity guards."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fi.alk.harness.contract import AgentContract
from fi.alk.harness.design import materialization as mat_mod
from fi.alk.harness.design.contract import design_contract
from fi.alk.harness.design.tools import BUILD_MATERIALIZED_NOW, DesignTools
from fi.alk.harness.design.workspace import (
    Proposal,
    load_design,
    open_design,
    save_design,
)
from fi.alk.harness.releases import ReleaseError
from fi.alk.harness.scenario_tools import materialization_tool_server
from fi.alk.harness.scenarios import materialized_authoring_protocol
from fi.alk.harness.world.runtime import GeneratedWorld
from fi.alk.synth.materialize import MaterializationResult
from fi.alk.synth.multimodal.ui import (
    UI_THEMES,
    UIActionSpec,
    UIScreenSpec,
    build_ui_tasks,
)

_PNG_1X1 = b"\x89PNG\r\n\x1a\n" + b"0" * 32


def _make_tools(
    workspace: Path,
    *,
    modality: str = "ocr_document",
    use_cases: list[str] | None = None,
) -> tuple[DesignTools, GeneratedWorld]:
    design = open_design(
        workspace,
        name="prompt_ux_env",
        requirements="Test distinct prompts and passes_when conditions.",
        modality=modality,
    )
    proposal = Proposal(
        one_liner="Synthetic UX test env",
        summary="Validates prompt diversity and distinct passes_when.",
        modality=modality,
        use_cases=use_cases or ["Extraction", "Damage & Occlusion"],
    )
    save_design(
        workspace, design.model_copy(update={"proposal": proposal, "stage": "suite"})
    )
    world = GeneratedWorld()
    world.name = "prompt_ux_env"
    world.tools = []
    world.handlers = {}

    async def _approve(_q: str, _o: list[dict[str, str]]) -> str:
        return "approve"

    contract = design_contract(workspace, load_design(workspace))
    tools = DesignTools(
        workspace,
        world,
        contract,
        approve=_approve,
        postgres_dsn=lambda: "postgresql://unused@localhost/unused",
        output=workspace / "design-output",
        view_proof=SimpleNamespace(
            scenario=lambda *_a, **_kw: "", definitions=lambda: []
        ),
    )
    return tools, world


def _stub_result(
    *,
    prompt: str,
    verifier_id: str = "document_fields.v1",
    occluded_fields: list[str] | None = None,
    media_kind: str = "image",
) -> MaterializationResult:
    gt: dict[str, Any] = {
        "fields": {"invoice_number": "INV-101", "grand_total": 500.0},
        "occluded_fields": list(occluded_fields or ()),
        "verifier_id": verifier_id,
    }
    return MaterializationResult(
        media_kind=media_kind,  # type: ignore[arg-type]
        media_mime="image/png" if media_kind == "image" else None,
        media_bytes=_PNG_1X1 if media_kind == "image" else None,
        sample_rate=None,
        ground_truth=gt,
        prompt=prompt,
        verifier_id=verifier_id,
        quality={"passed": True, "gate_results": [{"gate": "ok", "passed": True}]},
        digest="sha256:" + "a" * 64,
        metadata={"width": 860, "height": 1120},
    )


def test_tool_schemas_expose_top_level_prompt_and_passes_when(tmp_path: Path) -> None:
    tools, world = _make_tools(tmp_path, modality="ocr_document")
    try:
        server = tools.server()
        by_name = {spec.name: spec for spec in server.tools}
        single_props = by_name["materialize_scenario"].input_schema["properties"]
        batch_props = by_name["materialize_batch"].input_schema["properties"][
            "scenarios"
        ]["items"]["properties"]
        for props in (single_props, batch_props):
            assert "prompt" in props
            assert "passes_when" in props
            assert props["prompt"]["type"] in ("string", ["string", "null"])
            assert props["passes_when"]["type"] in ("string", ["string", "null"])
    finally:
        world.close()

    # Code-authoring materialization_tool_server reuses DesignTools.server() and inherits both fields.
    contract = AgentContract(
        agent="ocr_agent",
        one_liner="Extracts invoice fields",
        modality="chat",
        input_modality="ocr_document",
        real_use_cases=["Extraction"],
    )
    mat_srv = materialization_tool_server(contract, tmp_path / "code_ws")
    assert mat_srv is not None
    mat_by_name = {spec.name: spec for spec in mat_srv.tools}
    assert "prompt" in mat_by_name["materialize_scenario"].input_schema["properties"]
    assert (
        "passes_when" in mat_by_name["materialize_scenario"].input_schema["properties"]
    )
    assert (
        "prompt"
        in mat_by_name["materialize_batch"].input_schema["properties"]["scenarios"][
            "items"
        ]["properties"]
    )
    assert (
        "passes_when"
        in mat_by_name["materialize_batch"].input_schema["properties"]["scenarios"][
            "items"
        ]["properties"]
    )


def test_top_level_prompt_forwarding_and_passes_when_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured_directives: list[dict[str, Any]] = []

    def _fake_one(
        directive: dict[str, Any], *, seed: int, split: str, cache_dir: Path | None
    ) -> MaterializationResult:
        del seed, split, cache_dir
        captured_directives.append(directive)
        spec_prompt = str(
            (directive.get("spec") or {}).get("prompt") or "Default fallback prompt"
        )
        return _stub_result(prompt=spec_prompt, verifier_id="document_fields.v1")

    monkeypatch.setattr(mat_mod, "_materialize_one", _fake_one)

    tools, world = _make_tools(tmp_path)
    try:
        # 1. Top-level prompt forwards into spec.prompt, and top-level passes_when writes scenario["tests"].
        res = asyncio.run(
            tools.materialize_scenario(
                {
                    "name": "Duplicate Invoice Escalation",
                    "brief": "Scanned GST invoice with duplicate reference number and faded stamp.",
                    "prompt": "Audit this GST invoice for AP intake and return invoice_number and grand_total.",
                    "passes_when": "Extracts invoice_number and grand_total accurately as JSON.",
                    "use_case": "Extraction",
                    "split": "train",
                    "sub_goals": ["field:invoice_number", "field:grand_total"],
                    "materialization": {
                        "type": "document",
                        "spec": {"family": "invoice"},
                    },
                }
            )
        )
        assert not res.get("is_error"), res
        assert captured_directives[-1]["spec"]["prompt"] == (
            "Audit this GST invoice for AP intake and return invoice_number and grand_total."
        )
        sc_key_1 = json.loads(res["content"][0]["text"])["scenario_key"]
        doc = json.loads(
            (tmp_path / "scenarios" / sc_key_1 / "scenario.json").read_text(
                encoding="utf-8"
            )
        )
        assert (
            doc["instruction"]
            == "Audit this GST invoice for AP intake and return invoice_number and grand_total."
        )
        assert (
            doc["tests"]
            == "Extracts invoice_number and grand_total accurately as JSON."
        )
        assert doc["tests"] != doc["brief"]

        # 2. Explicit spec.prompt takes precedence over top-level prompt.
        res2 = asyncio.run(
            tools.materialize_scenario(
                {
                    "name": "Explicit Spec Prompt Precedence",
                    "brief": "Checks that explicit spec.prompt is not overwritten.",
                    "prompt": "Top-level prompt ignored when spec.prompt is set.",
                    "tests": "Matches all invoice fields via alias tests field.",
                    "use_case": "Extraction",
                    "split": "train",
                    "sub_goals": ["field:grand_total"],
                    "materialization": {
                        "type": "document",
                        "spec": {
                            "family": "invoice",
                            "prompt": "Explicit spec-level prompt wins.",
                        },
                    },
                }
            )
        )
        assert not res2.get("is_error"), res2
        assert (
            captured_directives[-1]["spec"]["prompt"]
            == "Explicit spec-level prompt wins."
        )
        sc_key_2 = json.loads(res2["content"][0]["text"])["scenario_key"]
        doc2 = json.loads(
            (tmp_path / "scenarios" / sc_key_2 / "scenario.json").read_text(
                encoding="utf-8"
            )
        )
        assert doc2["tests"] == "Matches all invoice fields via alias tests field."

        # 3. Rejects passes_when == brief (case-insensitive & whitespace-normalized).
        res_dup = asyncio.run(
            tools.materialize_scenario(
                {
                    "name": "Duplicate Brief And Passes When",
                    "brief": "Torn corner obscures the invoice total.",
                    "passes_when": "  TORN   corner obscures the invoice total. ",
                    "use_case": "Damage & Occlusion",
                    "split": "train",
                    "sub_goals": ["field:grand_total"],
                    "materialization": {
                        "type": "document",
                        "spec": {"family": "invoice"},
                    },
                }
            )
        )
        assert res_dup.get("is_error") is True
        assert "distinct from 'brief'" in res_dup["content"][0]["text"]
    finally:
        world.close()


@pytest.mark.parametrize(
    ("verifier_id", "dtype", "domain", "expected_fragment"),
    [
        (
            "document_fields_with_damage.v1",
            "document",
            "invoice",
            "null for torn/redacted",
        ),
        ("document_fields.v1", "document", "invoice", "structured JSON fields"),
        ("asr_error_rate.v1", "utterance", "banking_ivr", "WER threshold"),
        (
            "spoken_entities.v1",
            "utterance",
            "banking_ivr",
            "post-repair" if False else "self-repair",
        ),
        ("bbox_grounding.v1", "visual", "ui", "bounding box"),
        ("numeric_answer.v1", "visual", "charts", "numeric answer"),
        ("table_qa.v1", "visual", "dashboard", "table cells"),
        ("portsim_berth.v1", "procedural_task", "portsim", "CP-SAT"),
        ("airops_recovery.v1", "procedural_task", "airops", "HiGHS"),
        ("wordle_exact.v1", "procedural_task", "wordle", "5-letter"),
        ("card_arithmetic.v1", "procedural_task", "cards", "exact target"),
        (
            "sqlfix_result.v1",
            "procedural_task",
            "sqlfix",
            "visible and hidden datasets",
        ),
    ],
)
def test_synthesized_passes_when_fallback_never_duplicates_brief(
    verifier_id: str,
    dtype: str,
    domain: str,
    expected_fragment: str,
) -> None:
    brief = "Short scenario description for legacy caller."
    out = mat_mod._synthesize_passes_when(
        verifier_id=verifier_id,
        directive={"type": dtype, "spec": {"domain": domain}},
        brief=brief,
    )
    assert out
    assert out.lower() != brief.lower()
    assert expected_fragment.lower() in out.lower()


def test_prompt_diversity_guard_unit_and_batch_and_seal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1-2 scenarios never fail diversity guard.
    assert mat_mod.prompt_diversity_problem(["Same prompt"]) is None
    assert mat_mod.prompt_diversity_problem(["Same prompt", "Same prompt"]) is None
    # 3 identical scenarios fail (100% identical when n >= 3).
    assert mat_mod.prompt_diversity_problem(["Same prompt"] * 3) is not None
    # 3 with 2 identical + 1 distinct passes.
    assert mat_mod.prompt_diversity_problem(["Same", "Same", "Different"]) is None
    # 4 scenarios with 2/4 identical passes (not strictly > half).
    assert mat_mod.prompt_diversity_problem(["Same", "Same", "B", "C"]) is None
    # 4 scenarios with 3/4 identical fails (> half).
    assert (
        mat_mod.prompt_diversity_problem(["Same", "Same", "Same", "Other"]) is not None
    )
    # 10 scenarios with 6/10 identical fails.
    assert (
        mat_mod.prompt_diversity_problem(
            ["Boilerplate"] * 6 + [f"P{i}" for i in range(4)]
        )
        is not None
    )

    # End-to-end materialize_batch rejects 4 scenarios with identical boilerplate prompts.
    ws = tmp_path / "batch_ws"
    monkeypatch.setattr(
        mat_mod,
        "_materialize_many",
        lambda directives, **_kw: [
            _stub_result(
                prompt=str((d.get("spec") or {}).get("prompt") or "Extract all fields.")
            )
            for d in directives
        ],
    )
    boilerplate_scenarios = [
        {
            "name": f"Invoice Case {i}",
            "scenario_key": f"invoice_case_{i}",
            "brief": f"Edge case {i} brief.",
            "use_case": "Extraction",
            "split": "train" if i < 3 else "test",
            "sub_goals": ["field:grand_total"],
            "materialization": {"type": "document", "spec": {"family": "invoice"}},
        }
        for i in range(4)
    ]
    payload, is_err = mat_mod.materialize_batch_in_workspace(
        ws,
        design_name="dup_prompts",
        modality="ocr_document",
        args={"scenarios": boilerplate_scenarios},
    )
    assert is_err is True
    assert payload["error"] == "prompt_diversity_failed"
    assert payload["succeeded_count"] == 0

    # Supplying distinct top-level prompts succeeds cleanly!
    distinct_scenarios = [
        {
            **item,
            "prompt": f"Scenario {idx}: perform specialized AP intake check #{idx} on this invoice.",
            "passes_when": f"Accurately extracts fields for AP intake check #{idx}.",
        }
        for idx, item in enumerate(boilerplate_scenarios)
    ]
    ok_payload, ok_err = mat_mod.materialize_batch_in_workspace(
        ws,
        design_name="dup_prompts",
        modality="ocr_document",
        args={"scenarios": distinct_scenarios},
    )
    assert ok_err is False, ok_payload
    assert ok_payload["succeeded_count"] == 4

    # If someone mutates scenario.json to have identical instructions, finalize/verify catches it!
    for idx in range(4):
        sc_path = ws / "scenarios" / f"invoice_case_{idx}" / "scenario.json"
        sc_doc = json.loads(sc_path.read_text(encoding="utf-8"))
        sc_doc["instruction"] = "Identical boilerplate instruction."
        sc_path.write_text(json.dumps(sc_doc), encoding="utf-8")

    with pytest.raises(ReleaseError) as exc_info:
        mat_mod.finalize_materialized_workspace(ws, modality="ocr_document")
    assert exc_info.value.code == "design_prompt_diversity_failed"


def test_multimodal_ui_build_ui_tasks_honors_custom_prompt_and_preserves_schema_keys() -> (
    None
):
    screen = UIScreenSpec(
        screen_type="dashboard",
        theme_id="saas_light",
        title="Operations Overview",
        subtitle="Snapshot 2026-05-01",
        brand="Northstar Ops",
        fields={"monthly_revenue": "$125,000.00", "open_tickets": 12},
        field_types={"monthly_revenue": "currency", "open_tickets": "int"},
        actions=(
            UIActionSpec("btn_export", "Export CSV", "export metrics", "primary"),
            UIActionSpec("btn_report", "Create Report", "create report", "secondary"),
            UIActionSpec("btn_refresh", "Refresh Data", "refresh data", "secondary"),
            UIActionSpec("btn_alerts", "Manage Alerts", "manage alerts", "danger"),
        ),
        html="<html></html>",
        split="train",
    )
    assert screen.theme_id in UI_THEMES
    tasks = build_ui_tasks(
        screen,
        image_width=1280,
        image_height=840,
        layout_regions=[{"label": "title", "bbox": [10, 10, 200, 40]}],
        seed=42,
        task_types=("fields", "layout"),
        custom_prompt="As an SRE on-call auditor, read the key KPI metrics from this console.",
    )
    fields_task = tasks[0]
    assert fields_task.task_kind == "fields"
    assert "As an SRE on-call auditor" in fields_task.prompt
    # Required exact JSON output keys must always be preserved cleanly for grading!
    assert "monthly_revenue" in fields_task.prompt
    assert "open_tickets" in fields_task.prompt

    # MCQ custom prompt keeps A/B/C/D options intact.
    mcq_tasks = build_ui_tasks(
        screen,
        image_width=1280,
        image_height=840,
        layout_regions=[],
        seed=42,
        task_types=("mcq",),
        custom_prompt="Audit the toolbar carefully and choose the matching control.",
    )
    assert len(mcq_tasks) == 1
    assert "Audit the toolbar carefully" in mcq_tasks[0].prompt
    assert "A)" in mcq_tasks[0].prompt and "D)" in mcq_tasks[0].prompt


def test_builder_instructions_require_distinct_prompt_passes_when_and_plain_unicode() -> (
    None
):
    assert "passes_when" in BUILD_MATERIALIZED_NOW
    assert "prompt" in BUILD_MATERIALIZED_NOW
    assert "LaTeX" in BUILD_MATERIALIZED_NOW

    contract = AgentContract(
        agent="speech_agent",
        one_liner="Transcribes Indian telephony calls",
        modality="chat",
        input_modality="speech_asr",
        real_use_cases=["Telephony Transcription"],
    )
    proto = materialized_authoring_protocol(
        contract, Path("/tmp/nonexistent-test-dir"), wanted=6
    )
    assert "`prompt`" in proto
    assert "`passes_when`" in proto
    assert "LaTeX" in proto
    assert "μ-law" in proto
