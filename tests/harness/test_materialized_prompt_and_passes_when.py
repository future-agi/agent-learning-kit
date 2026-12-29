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
    idx: int = 0,
) -> MaterializationResult:
    gt: dict[str, Any] = {
        "fields": {"invoice_number": f"INV-{101 + idx}", "grand_total": 500.0 + idx},
        "page_text": f"Invoice INV-{101 + idx} Total {500.0 + idx:.2f}",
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
        ("fleurs_asr.v1", "utterance", "multilingual_asr", "WER/CER threshold"),
        (
            "spoken_entities.v1",
            "utterance",
            "banking_ivr",
            "self-repair",
        ),
        ("bbox_grounding.v1", "visual", "ui", "bounding box"),
        ("numeric_answer.v1", "visual", "charts", "numeric answer"),
        ("descriptive_vqa.v1", "visual", "charts", "grounded factual detail"),
        ("table_qa.v1", "visual", "dashboard", "table cells"),
        ("synthetic_dispatch.v1", "document", "invoice", "synthetic evaluation checks"),
        ("exact_match.v1", "document", "invoice", "exact expected answer"),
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
    assert payload["failed_count"] == 4
    assert len(payload["failed"]) == 4
    assert all(f["error"] == "prompt_diversity_failed" for f in payload["failed"])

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


def test_f3_promoted_prompt_frames_without_destroying_task_defining_prompts() -> None:
    from fi.alk.synth.materialize import compose_framed_prompt
    from fi.alk.synth.procedural.factory import materialize_task

    # 1. Cards: custom prompt prepends framing while preserving card ranks & target.
    cards_res = materialize_task(
        {
            "domain": "cards",
            "difficulty_tier": "easy",
            "prompt": "Solve this mental arithmetic puzzle for the trading desk.",
            "parameters": {"n_cards": 4},
        },
        seed=101,
        split="train",
    )
    assert cards_res.prompt.startswith(
        "Solve this mental arithmetic puzzle for the trading desk."
    )
    assert str(cards_res.ground_truth["target"]) in cards_res.prompt
    for c in cards_res.ground_truth["cards"]:
        assert str(c["rank"]) in cards_res.prompt

    # 2. SQLFix: custom prompt prepends framing while preserving DDL + buggy SQL + business spec.
    sql_res = materialize_task(
        {
            "domain": "sqlfix",
            "difficulty_tier": "easy",
            "prompt": "Acting as staff analytics engineer, repair this billing query.",
            "parameters": {"bug_class": "join_fanout"},
        },
        seed=55,
        split="train",
    )
    assert "Acting as staff analytics engineer" in sql_res.prompt
    assert "CREATE TABLE" in sql_res.prompt
    assert sql_res.ground_truth["buggy_sql"].splitlines()[0].strip() in sql_res.prompt

    # 3. Wordle & PortSim: custom prompt prepends framing while preserving scenario rules.
    wordle_res = materialize_task(
        {
            "domain": "wordle",
            "difficulty_tier": "medium",
            "prompt": "Tournament Wordle round 3 — track eliminated letters carefully.",
            "parameters": {"adversarial": False},
        },
        seed=7,
        split="train",
    )
    assert "Tournament Wordle round 3" in wordle_res.prompt
    assert "Play Wordle (medium tier)!" in wordle_res.prompt

    # PortSim framing tested when optional [bench-or] solver is installed.
    try:
        import ortools  # noqa: F401
    except ImportError:
        ortools = None  # type: ignore[assignment]
    if ortools is not None:
        port_res = materialize_task(
            {
                "domain": "portsim",
                "difficulty_tier": "easy",
                "prompt": "Emergency port dispatcher briefing:",
            },
            seed=7,
            split="train",
        )
        assert "Emergency port dispatcher briefing:" in port_res.prompt
        assert "PortSim Berth Allocation" in port_res.prompt

    # 4. UI grounding, layout, table_qa, and MCQ (F10) preserve generated targets/schemas/options.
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
        table_cells=({"row": 0, "col": "Region", "value": "EMEA"},),
        html="<html></html>",
        split="train",
    )
    readback = {
        "viewport": {"width": 1280, "height": 840},
        "elements": [
            {
                "gt_id": "btn_export",
                "role": "button",
                "innerText": "Export CSV",
                "rect": {"x": 20, "y": 20, "width": 140, "height": 36},
                "visible": True,
                "occluded": False,
                "disabled": False,
                "clickable": True,
                "center_hit": True,
            }
        ],
    }
    grounding_tasks = build_ui_tasks(
        screen,
        image_width=1280,
        image_height=840,
        layout_regions=[{"label": "title", "bbox": [10, 10, 200, 40]}],
        seed=42,
        task_types=("grounding",),
        readback=readback,
        custom_prompt="QA smoke test:",
    )
    assert "QA smoke test:" in grounding_tasks[0].prompt
    assert "Export CSV" in grounding_tasks[0].prompt
    assert "1280x840" in grounding_tasks[0].prompt

    layout_tasks = build_ui_tasks(
        screen,
        image_width=1280,
        image_height=840,
        layout_regions=[{"label": "title", "bbox": [10, 10, 200, 40]}],
        seed=42,
        task_types=("layout",),
        custom_prompt="Inspect page hierarchy:",
    )
    assert "Inspect page hierarchy:" in layout_tasks[0].prompt
    assert '{"label", "bbox"}' in layout_tasks[0].prompt

    table_tasks = build_ui_tasks(
        screen,
        image_width=1280,
        image_height=840,
        layout_regions=[],
        seed=42,
        task_types=("table_qa",),
        custom_prompt="Finance audit pass:",
    )
    assert "Finance audit pass:" in table_tasks[0].prompt
    assert '{"row", "col", "value"}' in table_tasks[0].prompt

    # R2-F8: Builder-invented A)-D) options are stripped so ONLY ONE verified option set appears.
    mcq_tasks = build_ui_tasks(
        screen,
        image_width=1280,
        image_height=840,
        layout_regions=[],
        seed=42,
        task_types=("mcq",),
        custom_prompt="Audit the toolbar carefully:\nA) Fake1\nB) Fake2\nC) Help\nD) Fake4",
    )
    assert "Audit the toolbar carefully:" in mcq_tasks[0].prompt
    assert "Fake1" not in mcq_tasks[0].prompt
    assert "Fake4" not in mcq_tasks[0].prompt
    opts = mcq_tasks[0].metadata["options"]
    opt_prefixes = [
        line.strip()[:2]
        for line in mcq_tasks[0].prompt.splitlines()
        if line.strip().startswith(("A) ", "B) ", "C) ", "D) "))
    ]
    assert opt_prefixes == ["A)", "B)", "C)", "D)"]
    for letter in ("A", "B", "C", "D"):
        assert f"{letter}) {opts[letter]}" in mcq_tasks[0].prompt

    # Inline A) ... B) ... fake options are also stripped cleanly.
    mcq_inline = build_ui_tasks(
        screen,
        image_width=1280,
        image_height=840,
        layout_regions=[],
        seed=42,
        task_types=("mcq",),
        custom_prompt="Select the right control: A) Foo B) Bar C) Baz D) Qux",
    )
    assert "Select the right control:" in mcq_inline[0].prompt
    assert "Foo" not in mcq_inline[0].prompt
    inline_prefixes = [
        line.strip()[:2]
        for line in mcq_inline[0].prompt.splitlines()
        if line.strip().startswith(("A) ", "B) ", "C) ", "D) "))
    ]
    assert inline_prefixes == ["A)", "B)", "C)", "D)"]

    # compose_framed_prompt does not duplicate when generated prompt is already embedded.
    assert (
        compose_framed_prompt("Prefix\n\nTask body", "Task body")
        == "Prefix\n\nTask body"
    )


def test_f4_diversity_gate_exempts_speech_asr_and_procedural_sim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fi.alk.synth.speech.factory import DEFAULT_ASR_PROMPT

    # Unit checks: ASR and procedural_sim are exempt; ocr_document and multimodal_vqa are enforced.
    assert (
        mat_mod.prompt_diversity_problem(
            [DEFAULT_ASR_PROMPT] * 6, modality="speech_asr"
        )
        is None
    )
    assert (
        mat_mod.prompt_diversity_problem(
            ["Play Wordle (hard tier)! Guess the secret 5-letter English word."] * 6,
            modality="procedural_sim",
        )
        is None
    )
    assert mat_mod.prompt_diversity_problem([DEFAULT_ASR_PROMPT] * 6) is None
    assert (
        mat_mod.prompt_diversity_problem(
            ["Extract all fields."] * 4, modality="ocr_document"
        )
        is not None
    )
    assert (
        mat_mod.prompt_diversity_problem(
            ["Analyze this chart."] * 4, modality="multimodal_vqa"
        )
        is not None
    )

    # End-to-end speech_asr workspace with 4 identical DEFAULT_ASR_PROMPT scenarios materializes & seals cleanly.
    ws = tmp_path / "asr_ws"
    monkeypatch.setattr(
        mat_mod,
        "_materialize_many",
        lambda directives, **_kw: [
            MaterializationResult(
                media_kind="audio",
                media_mime="audio/wav",
                media_bytes=b"RIFF" + b"0" * 40,
                sample_rate=16000,
                ground_truth={
                    "written_form": f"Patient appointment number {idx} confirmed.",
                    "verifier_id": "asr_error_rate.v1",
                },
                prompt=DEFAULT_ASR_PROMPT,
                verifier_id="asr_error_rate.v1",
                quality={
                    "passed": True,
                    "gate_results": [{"gate": "ok", "passed": True}],
                },
                digest=f"sha256:{idx:064x}",
                metadata={"domain": "clinic_intake", "acoustic_profile": "telephony_8k"},
            )
            for idx, _d in enumerate(directives)
        ],
    )
    asr_scenarios = [
        {
            "name": f"Clinic Call {i}",
            "scenario_key": f"clinic_call_{i}",
            "brief": f"Telephony intake call scenario {i}.",
            "use_case": "Telephony ASR",
            "split": "train" if i < 3 else "test",
            "sub_goals": ["asr_wer"],
            "materialization": {
                "type": "utterance",
                "spec": {"domain": "clinic_intake"},
            },
        }
        for i in range(4)
    ]
    payload, is_err = mat_mod.materialize_batch_in_workspace(
        ws,
        design_name="asr_env",
        modality="speech_asr",
        args={"scenarios": asr_scenarios},
    )
    assert is_err is False, payload
    assert payload["succeeded_count"] == 4
    summary = mat_mod.finalize_materialized_workspace(ws, modality="speech_asr")
    assert summary["materialized_count"] == 4


def test_f8_punctuation_normalization_gt_leak_scan_and_incremental_diversity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _fake_one(
        directive: dict[str, Any], *, seed: int, split: str, cache_dir: Path | None
    ) -> MaterializationResult:
        del seed, split, cache_dir
        spec_prompt = str(
            (directive.get("spec") or {}).get("prompt")
            or "Extract invoice fields as JSON."
        )
        return MaterializationResult(
            media_kind="image",
            media_mime="image/png",
            media_bytes=_PNG_1X1,
            sample_rate=None,
            ground_truth={
                "fields": {"invoice_number": "INV-998877", "grand_total": 4250.75},
                "occluded_fields": [],
                "verifier_id": "document_fields.v1",
            },
            prompt=spec_prompt,
            verifier_id="document_fields.v1",
            quality={"passed": True, "gate_results": [{"gate": "ok", "passed": True}]},
            digest="sha256:" + "c" * 64,
            metadata={"width": 860, "height": 1120},
        )

    monkeypatch.setattr(mat_mod, "_materialize_one", _fake_one)

    tools, world = _make_tools(tmp_path)
    try:
        # 1. Trailing punctuation cannot bypass passes_when == brief check.
        res_punct = asyncio.run(
            tools.materialize_scenario(
                {
                    "name": "Punctuation Bypass",
                    "brief": "Faded thermal receipt with coffee stain",
                    "passes_when": "Faded thermal receipt with coffee stain.",
                    "prompt": "Audit receipt #1 for expense reimbursement.",
                    "use_case": "Extraction",
                    "split": "train",
                    "sub_goals": ["field:grand_total"],
                    "materialization": {
                        "type": "document",
                        "spec": {"family": "invoice"},
                    },
                }
            )
        )
        assert res_punct.get("is_error") is True
        assert "distinct from 'brief'" in res_punct["content"][0]["text"]

        # 2. Test-split passes_when leaking GT value is rejected (INV-2).
        res_leak_pw = asyncio.run(
            tools.materialize_scenario(
                {
                    "name": "Leaky Passes When",
                    "brief": "Held-out invoice extraction scenario.",
                    "prompt": "Audit held-out invoice for AP filing.",
                    "passes_when": "Extracts invoice_number INV-998877 and exact total.",
                    "use_case": "Extraction",
                    "split": "test",
                    "sub_goals": ["field:invoice_number"],
                    "materialization": {
                        "type": "document",
                        "spec": {"family": "invoice"},
                    },
                }
            )
        )
        assert res_leak_pw.get("is_error") is True
        assert "INV-2" in res_leak_pw["content"][0]["text"]

        # 3. Test-split prompt leaking GT value is rejected (INV-2).
        res_leak_prompt = asyncio.run(
            tools.materialize_scenario(
                {
                    "name": "Leaky Prompt",
                    "brief": "Held-out invoice extraction scenario.",
                    "prompt": "Verify invoice total 4250.75 on this document.",
                    "passes_when": "Extracts all visible invoice fields accurately.",
                    "use_case": "Extraction",
                    "split": "test",
                    "sub_goals": ["field:grand_total"],
                    "materialization": {
                        "type": "document",
                        "spec": {"family": "invoice"},
                    },
                }
            )
        )
        assert res_leak_prompt.get("is_error") is True
        assert "INV-2" in res_leak_prompt["content"][0]["text"]

        # 4. Clean test-split scenario omits raw `seed` from public scenario.json metadata.
        res_clean_test = asyncio.run(
            tools.materialize_scenario(
                {
                    "name": "Clean Heldout Invoice",
                    "brief": "Held-out invoice with rotated scan.",
                    "prompt": "Review this rotated scan for AP posting and extract structured fields.",
                    "passes_when": "Extracts invoice_number and grand_total accurately.",
                    "use_case": "Extraction",
                    "split": "test",
                    "sub_goals": ["field:invoice_number"],
                    "materialization": {
                        "type": "document",
                        "spec": {"family": "invoice"},
                    },
                }
            )
        )
        assert not res_clean_test.get("is_error"), res_clean_test
        clean_key = json.loads(res_clean_test["content"][0]["text"])["scenario_key"]
        clean_doc = json.loads(
            (tmp_path / "scenarios" / clean_key / "scenario.json").read_text(
                encoding="utf-8"
            )
        )
        assert "seed" not in clean_doc["metadata"]

        # 5. Tampering with test-split scenario.json `tests` to leak GT is caught at seal/finalize.
        clean_doc["tests"] = "Passes when grand_total equals 4250.75."
        (tmp_path / "scenarios" / clean_key / "scenario.json").write_text(
            json.dumps(clean_doc), encoding="utf-8"
        )
        with pytest.raises(ReleaseError) as exc_info:
            mat_mod.finalize_materialized_workspace(tmp_path, modality="ocr_document")
        assert exc_info.value.code == "design_inv2_violation"
    finally:
        world.close()

    # 6. Incremental diversity guard rejects repeated identical single-scenario calls on the 3rd call.
    ws_inc = tmp_path / "inc_ws"
    for i in range(2):
        payload, is_err = mat_mod.materialize_scenario_in_workspace(
            ws_inc,
            design_name="inc_env",
            modality="ocr_document",
            args={
                "name": f"Invoice {i}",
                "scenario_key": f"invoice_{i}",
                "brief": f"Brief {i}",
                "prompt": "Identical boilerplate prompt.",
                "use_case": "Extraction",
                "split": "train",
                "sub_goals": ["field:grand_total"],
                "materialization": {"type": "document", "spec": {"family": "invoice"}},
            },
        )
        assert is_err is False, payload

    payload_3, is_err_3 = mat_mod.materialize_scenario_in_workspace(
        ws_inc,
        design_name="inc_env",
        modality="ocr_document",
        args={
            "name": "Invoice 2",
            "scenario_key": "invoice_2",
            "brief": "Brief 2",
            "prompt": "Identical boilerplate prompt.",
            "use_case": "Extraction",
            "split": "train",
            "sub_goals": ["field:grand_total"],
            "materialization": {"type": "document", "spec": {"family": "invoice"}},
        },
    )
    assert is_err_3 is True
    assert payload_3["error"] == "prompt_diversity_failed"
    assert not (ws_inc / "scenarios" / "invoice_2").exists()


def test_r2_f2_f9_prompt_source_legacy_seal_page_ocr_and_builder_boilerplate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fi.alk.synth.speech.factory import DEFAULT_ASR_PROMPT

    # 1. R2-F2: Legacy OCR workspace (4 identical scenarios with NO prompt_source in metadata)
    #    always reseals cleanly without breaking pre-existing workspaces!
    legacy_ws = tmp_path / "legacy_ocr_ws"
    monkeypatch.setattr(
        mat_mod,
        "_materialize_many",
        lambda directives, **_kw: [
            _stub_result(
                prompt=str(
                    (d.get("spec") or {}).get("prompt")
                    or "Extract the following fields from this invoice."
                ),
                verifier_id="document_fields.v1",
                idx=idx,
            )
            for idx, d in enumerate(directives)
        ],
    )
    distinct_items = [
        {
            "name": f"Invoice Legacy {i}",
            "scenario_key": f"invoice_legacy_{i}",
            "brief": f"Legacy invoice {i}.",
            "prompt": f"Custom distinct prompt #{i}.",
            "use_case": "Extraction",
            "split": "train" if i < 3 else "test",
            "sub_goals": ["field:grand_total"],
            "materialization": {"type": "document", "spec": {"family": "invoice"}},
        }
        for i in range(4)
    ]
    ok_p, ok_e = mat_mod.materialize_batch_in_workspace(
        legacy_ws,
        design_name="legacy_ocr",
        modality="ocr_document",
        args={"scenarios": distinct_items},
    )
    assert ok_e is False, ok_p
    # Simulate pre-existing legacy workspace: strip `prompt_source` and set identical default prompts.
    for i in range(4):
        sc_path = legacy_ws / "scenarios" / f"invoice_legacy_{i}" / "scenario.json"
        sc_doc = json.loads(sc_path.read_text(encoding="utf-8"))
        sc_doc["instruction"] = "Extract the following fields from this invoice."
        sc_doc["metadata"].pop("prompt_source", None)
        sc_path.write_text(json.dumps(sc_doc), encoding="utf-8")
    summary = mat_mod.finalize_materialized_workspace(
        legacy_ws, modality="ocr_document"
    )
    assert summary["materialized_count"] == 4

    # 2. R2-F2: Pure latex default-prompt OCR batch & page_ocr with allow_shared_prompt=True pass & seal.
    monkeypatch.setattr(
        mat_mod,
        "_materialize_many",
        lambda directives, **_kw: [
            _stub_result(
                prompt="Transcribe all visible text on this invoice document page in reading order.",
                verifier_id="ocr_cer.v1",
                idx=idx,
            )
            for idx, _d in enumerate(directives)
        ],
    )
    page_ocr_ws = tmp_path / "page_ocr_ws"
    page_ocr_items = [
        {
            "name": f"Page OCR {i}",
            "scenario_key": f"page_ocr_{i}",
            "brief": f"Full-page OCR scan {i}.",
            "use_case": "Page OCR",
            "split": "train" if i < 3 else "test",
            "sub_goals": ["page_ocr"],
            "materialization": {
                "type": "document",
                "spec": {"family": "invoice", "task_family": "page_ocr"},
            },
        }
        for i in range(4)
    ]
    p_ocr_res, p_ocr_err = mat_mod.materialize_batch_in_workspace(
        page_ocr_ws,
        design_name="page_ocr_env",
        modality="ocr_document",
        args={"scenarios": page_ocr_items, "allow_shared_prompt": True},
    )
    assert p_ocr_err is False, p_ocr_res
    assert p_ocr_res["succeeded_count"] == 4
    assert (
        mat_mod.finalize_materialized_workspace(page_ocr_ws, modality="ocr_document")[
            "materialized_count"
        ]
        == 4
    )

    # 3. R2-F9: Builder-supplied identical boilerplate on speech_asr, procedural_sim, & hybrid IS REJECTED,
    #    while system default prompts on speech_asr remain allowed.
    assert (
        mat_mod.prompt_diversity_problem(
            [DEFAULT_ASR_PROMPT] * 4,
            modality="speech_asr",
            prompt_sources=["default"] * 4,
        )
        is None
    )
    assert (
        mat_mod.prompt_diversity_problem(
            ["Same builder boilerplate ASR prompt."] * 4,
            modality="speech_asr",
            prompt_sources=["builder"] * 4,
        )
        is not None
    )
    assert (
        mat_mod.prompt_diversity_problem(
            ["Same builder boilerplate Wordle prompt."] * 4,
            modality="procedural_sim",
            prompt_sources=["builder"] * 4,
        )
        is not None
    )
    assert (
        mat_mod.prompt_diversity_problem(
            ["Same builder boilerplate hybrid prompt."] * 4,
            modality="hybrid",
            prompt_sources=["builder"] * 4,
        )
        is not None
    )

    # 4. Quality-failed items keep error="quality_gate_failed" even when remaining items trigger diversity.
    def _mixed_qual(
        directives: list[dict[str, Any]], **_kw: Any
    ) -> list[MaterializationResult]:
        out: list[MaterializationResult] = []
        for idx, _d in enumerate(directives):
            res = _stub_result(prompt="Identical boilerplate.")
            if idx == 0:
                res = res.model_copy(
                    update={"quality": {"passed": False, "gate_results": []}}
                )
            out.append(res)
        return out

    monkeypatch.setattr(mat_mod, "_materialize_many", _mixed_qual)
    mix_payload, mix_err = mat_mod.materialize_batch_in_workspace(
        tmp_path / "mix_ws",
        design_name="mix_env",
        modality="ocr_document",
        args={
            "scenarios": [
                {
                    "name": f"Mix {i}",
                    "scenario_key": f"mix_{i}",
                    "brief": f"Brief {i}",
                    "prompt": "Identical boilerplate.",
                    "use_case": "Extraction",
                    "split": "train",
                    "sub_goals": ["field:grand_total"],
                    "materialization": {
                        "type": "document",
                        "spec": {"family": "invoice"},
                    },
                }
                for i in range(4)
            ]
        },
    )
    assert mix_err is True
    by_key = {f["scenario_key"]: f["error"] for f in mix_payload["failed"]}
    assert by_key["mix_0"] == "quality_gate_failed"
    assert by_key["mix_1"] == "prompt_diversity_failed"


def test_r2_f3_document_layout_custom_prompt_preserves_contract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import io

    from PIL import Image, ImageDraw

    from fi.alk.synth.document import factory as doc_factory
    from fi.alk.synth.document.render import DomGtElement, RenderedDocument

    img = Image.new("RGB", (860, 1120), (245, 245, 245))
    draw = ImageDraw.Draw(img)
    draw.rectangle((40, 40, 820, 200), fill=(20, 30, 50))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    png_bytes = buf.getvalue()

    fake_rendered = RenderedDocument(
        png_bytes=png_bytes,
        image_width=860,
        image_height=1120,
        viewport={"width": 860, "height": 1120},
        gt_elements=(
            DomGtElement(
                key="invoice_number",
                role="field",
                field_type="string",
                inner_text="INV-1",
                text_content="INV-1",
                bbox=(40.0, 40.0, 240.0, 80.0),
                overflow=False,
                visible=True,
                font_family="Inter",
            ),
        ),
        errors=(),
        template_family="invoice",
    )
    monkeypatch.setattr(
        doc_factory,
        "render_document_html",
        lambda *_a, **_kw: fake_rendered,
    )
    monkeypatch.setattr(
        doc_factory,
        "extract_layout_regions_from_gt",
        lambda *_a, **_kw: [{"label": "title", "bbox": [10, 10, 200, 40]}],
    )
    monkeypatch.setattr(
        doc_factory,
        "extract_page_text_from_gt",
        lambda *_a, **_kw: "Invoice INV-1",
    )
    monkeypatch.setattr(
        doc_factory,
        "critique_document",
        lambda *_a, **_kw: [],
    )

    res = doc_factory.materialize_document(
        {
            "family": "invoice",
            "task_family": "layout",
            "prompt": "Audit the invoice page structure for compliance.",
        },
        seed=42,
        split="train",
    )
    assert "Audit the invoice page structure for compliance." in res.prompt
    assert "860x1120" in res.prompt
    assert '"label"' in res.prompt and '"bbox"' in res.prompt


def test_r2_f4_persona_of_redacts_held_out_outcome() -> None:
    from fi.alk.harness.platform import persona_of

    for held_out in (
        "test",
        "blind",
        "held_out",
        "held-out",
        "heldout",
        "holdout",
        "TEST",
    ):
        sc = SimpleNamespace(
            name="Heldout Case",
            scenario_key="heldout_case",
            split=held_out,
            instruction="Inspect the invoice.",
            tests="Secret held-out pass criterion.",
            persona={"name": "Auditor", "role": "Reviewer"},
        )
        rec = persona_of(sc)
        assert rec["outcome"] == "", f"expected empty outcome for split={held_out!r}"

    train_sc = SimpleNamespace(
        name="Train Case",
        scenario_key="train_case",
        split="train",
        instruction="Inspect the invoice.",
        tests="Extracts invoice total accurately.",
        persona={"name": "Auditor", "role": "Reviewer"},
    )
    assert persona_of(train_sc)["outcome"] == "Extracts invoice total accurately."


def test_public_spec_strips_secret_oracle_keys_across_all_splits(
    tmp_path: Path,
) -> None:
    # 1. Direct recursive sanitization strips all 6 secret oracle keys on BOTH train and test splits.
    raw_directive = {
        "type": "procedural_task",
        "spec": {
            "domain": "wordle",
            "difficulty_tier": "medium",
            "parameters": {
                "hard_mode": True,
                "target_word": "MATCH",
                "solution": "(8 / (3 - 8 / 3))",
                "solution_steps": ["8 / 3 = 8/3"],
                "oracle_sql": "SELECT id FROM t;",
                "hidden_seed_sql": "INSERT INTO t VALUES (1);",
                "secret_seed": 999999,
            },
            "nested": [
                {"keep": "ok", "target_word": "NIGHT", "oracle_sql": "SELECT 1;"}
            ],
        },
    }
    for split_name in ("train", "test"):
        pub = mat_mod._public_materialization_spec_for_split(raw_directive, split_name)
        dumped = json.dumps(pub)
        for forbidden in (
            "target_word",
            "solution",
            "solution_steps",
            "oracle_sql",
            "hidden_seed_sql",
            "secret_seed",
            "MATCH",
            "NIGHT",
        ):
            assert forbidden not in dumped, (
                f"{forbidden!r} leaked into {split_name} public_spec"
            )
    train_pub = mat_mod._public_materialization_spec_for_split(raw_directive, "train")
    assert train_pub["spec"]["parameters"]["hard_mode"] is True
    assert train_pub["spec"]["nested"] == [{"keep": "ok"}]

    # 2. End-to-end Train Wordle materialization with explicit target_word strips it from
    #    scenario.json while keeping the real target_word strictly in private/ground_truth/.
    ws = tmp_path / "wordle_train_ws"
    tools, world = _make_tools(ws, modality="procedural_sim", use_cases=["Wordle"])
    try:
        res = asyncio.run(
            tools.materialize_scenario(
                {
                    "name": "Wordle Train Match",
                    "scenario_key": "wordle_train_match",
                    "brief": "Deduce a 5-letter target word in standard mode.",
                    "passes_when": "Solves the 5-letter Wordle puzzle within 6 guesses.",
                    "use_case": "Wordle",
                    "split": "train",
                    "sub_goals": ["solve_wordle"],
                    "materialization": {
                        "type": "procedural_task",
                        "spec": {
                            "domain": "wordle",
                            "difficulty_tier": "medium",
                            "parameters": {"target_word": "MATCH", "hard_mode": True},
                        },
                    },
                }
            )
        )
        assert not res.get("is_error"), res
    finally:
        world.close()

    sc_doc = json.loads(
        (ws / "scenarios" / "wordle_train_match" / "scenario.json").read_text(
            encoding="utf-8"
        )
    )
    assert "target_word" not in json.dumps(sc_doc)
    assert "MATCH" not in json.dumps(sc_doc)
    assert sc_doc["materialization_spec"]["spec"]["parameters"] == {"hard_mode": True}

    summary = mat_mod.finalize_materialized_workspace(ws, modality="procedural_sim")
    assert summary["materialized_count"] == 1
    sealed_gt = json.loads(
        (ws / "private" / "ground_truth" / "wordle_train_match.json").read_text(
            encoding="utf-8"
        )
    )
    assert sealed_gt["target_word"] == "match"
    sealed_doc = json.loads(
        (ws / "scenarios" / "wordle_train_match" / "scenario.json").read_text(
            encoding="utf-8"
        )
    )
    assert "target_word" not in json.dumps(sealed_doc)
    assert "MATCH" not in json.dumps(sealed_doc)
