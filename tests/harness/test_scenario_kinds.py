"""Tests for Phase 4 Steps 4.1, 4.2, and 4.6:
- Browser and desktop kind files discovered via ``surface=...`` without altering voice/chat.
- ``write-scenarios/SKILL.md`` no longer leaks ``surface_task`` into voice/chat prompts.
- CUA writer brief paragraph appended only when a contract needs a surface.
- ``scenario_source._presented`` includes ``surface_task`` for CUA scenarios and omits it for chat.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

from fi.alk.harness.backends import ToolServer
from fi.alk.harness.catalogue import Catalogue, SubGoal
from fi.alk.harness.config import declared_modalities, discovered_skills
from fi.alk.harness.contract import AgentContract
from fi.alk.harness.folder import write_folder
from fi.alk.harness.scenario import Scenario, SurfaceInputFile, SurfaceTask
from fi.alk.harness.scenario_source import _presented, _provision_payload, load_one
from fi.alk.harness.scenarios import (
    WRITER,
    Slice,
    _surface_brief_paragraph,
    _surface_of,
    brief_for,
    writer_worker,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
SKILLS_ROOT = REPO_ROOT / "src" / "fi" / "alk" / "harness" / "skills"


# ---------------------------------------------------------------------------
# Step 4.1: Kind discovery & voice/chat byte-identical preservation
# ---------------------------------------------------------------------------


def test_voice_and_chat_discovered_skills_are_byte_identical_to_pre_surface_snapshots() -> (
    None
):
    assert declared_modalities() == ("chat", "voice")

    voice = discovered_skills(modality="voice")
    assert voice == discovered_skills(modality="voice", surface="")
    assert hashlib.sha256(voice.encode("utf-8")).hexdigest()[:16] == "eae11c51abd7aba2"
    assert "Writing scenarios for a browser agent" not in voice
    assert "Writing scenarios for a desktop agent" not in voice

    voice_vm = discovered_skills(modality="voice", voicemail="on")
    assert voice_vm == discovered_skills(modality="voice", voicemail="on", surface="")
    assert (
        hashlib.sha256(voice_vm.encode("utf-8")).hexdigest()[:16] == "e2900c477a5c9bfe"
    )

    chat = discovered_skills(modality="chat")
    assert chat == discovered_skills(modality="chat", surface="")
    assert hashlib.sha256(chat.encode("utf-8")).hexdigest()[:16] == "998c2bb78e6de731"
    assert "Writing scenarios for a browser agent" not in chat
    assert "Writing scenarios for a desktop agent" not in chat

    chat_conv = discovered_skills(modality="chat", conversational="yes")
    assert chat_conv == discovered_skills(
        modality="chat", conversational="yes", surface=""
    )
    assert (
        hashlib.sha256(chat_conv.encode("utf-8")).hexdigest()[:16] == "a43058ea65f8dcc2"
    )


def test_browser_and_desktop_kind_files_discovered_by_surface() -> None:
    browser_skills = discovered_skills(modality="chat", surface="browser")
    assert "Writing scenarios for a chat agent" in browser_skills
    assert "Writing scenarios for a browser agent" in browser_skills
    assert "Writing scenarios for a desktop agent" not in browser_skills
    for required in (
        "world.put(...)",
        'world.write_file("desktop"|"downloads"',
        "surface_task.input_files",
        "surface_task.auth_state",
    ):
        assert required in browser_skills

    desktop_skills = discovered_skills(modality="chat", surface="desktop")
    assert "Writing scenarios for a chat agent" in desktop_skills
    assert "Writing scenarios for a desktop agent" in desktop_skills
    assert "Writing scenarios for a browser agent" not in desktop_skills
    for required in (
        "world.put(...)",
        'world.write_file("desktop"|"downloads"',
        "surface_task.input_files",
        "surface_task.auth_state",
    ):
        assert required in desktop_skills


def test_write_scenarios_skill_no_longer_contains_surface_task() -> None:
    skill_text = (SKILLS_ROOT / "write-scenarios" / "SKILL.md").read_text(
        encoding="utf-8"
    )
    assert "surface_task" not in skill_text
    assert "## Browser and Desktop (Computer-Use) Scenarios" not in skill_text


def test_surface_of_contract_mapping() -> None:
    assert _surface_of(AgentContract(agent="voice-bot", modality="voice")) == ""
    assert _surface_of(AgentContract(agent="chat-bot", modality="chat")) == ""
    assert (
        _surface_of(
            AgentContract(
                agent="web-bot", modality="chat", environment_needs=["browser"]
            )
        )
        == "browser"
    )
    assert (
        _surface_of(
            AgentContract(
                agent="os-bot", modality="chat", environment_needs=["desktop"]
            )
        )
        == "desktop"
    )
    assert (
        _surface_of(
            AgentContract(
                agent="hybrid-bot",
                modality="chat",
                environment_needs=["browser", "desktop"],
            )
        )
        == "browser"
    )


# ---------------------------------------------------------------------------
# Step 4.2: CUA writer brief paragraph
# ---------------------------------------------------------------------------


def test_brief_for_chat_unchanged_and_cua_appends_surface_paragraph() -> None:
    mine = Slice(
        use_case="Approve pending invoices",
        count=4,
        angle="edge cases",
        why="core flow",
    )
    siblings = [mine, Slice(use_case="Export audit report", count=2)]
    callers = "\n\nUse ordinary names."

    chat_contract = AgentContract(agent="acme-agent", modality="chat")
    browser_contract = AgentContract(
        agent="acme-agent", modality="chat", environment_needs=["browser"]
    )
    desktop_contract = AgentContract(
        agent="acme-agent", modality="chat", environment_needs=["desktop"]
    )

    chat_brief = brief_for(chat_contract, mine, siblings, callers)
    assert "This agent acts in a" not in chat_brief
    assert "surface_task" not in chat_brief
    assert _surface_brief_paragraph(chat_contract) == ""

    browser_brief = brief_for(browser_contract, mine, siblings, callers)
    expected_browser_para = (
        "\n\nThis agent acts in a browser. Every scenario must carry a `surface_task` "
        "with `start_url` on a declared site, ≥1 verifier, and `input_files` for each file "
        "`setup_code` writes."
    )
    assert browser_brief == chat_brief + expected_browser_para

    desktop_brief = brief_for(desktop_contract, mine, siblings, callers)
    expected_desktop_para = (
        "\n\nThis agent acts in a desktop. Every scenario must carry a `surface_task` "
        "with `start_url` on a declared site, ≥1 verifier, and `input_files` for each file "
        "`setup_code` writes."
    )
    assert desktop_brief == chat_brief + expected_desktop_para


def test_writer_worker_instructions_include_surface_kind_and_paragraph_only_for_cua(
    tmp_path: Path, monkeypatch: Any
) -> None:
    from fi.alk.harness import scenarios as scenarios_mod

    monkeypatch.setattr(scenarios_mod, "world_summary", lambda _dest: "orders: 2 rows")
    server = ToolServer(name="scenario", version="0.1.0", tools=[])

    chat_contract = AgentContract(agent="acme-agent", modality="chat")
    browser_contract = AgentContract(
        agent="acme-agent", modality="chat", environment_needs=["browser"]
    )
    desktop_contract = AgentContract(
        agent="acme-agent", modality="chat", environment_needs=["desktop"]
    )

    chat_worker = writer_worker(chat_contract, tmp_path, server, budget=100)[WRITER]
    assert "Writing scenarios for a chat agent" in chat_worker.instructions
    assert "Writing scenarios for a browser agent" not in chat_worker.instructions
    assert "Writing scenarios for a desktop agent" not in chat_worker.instructions
    assert "This agent acts in a" not in chat_worker.instructions

    browser_worker = writer_worker(browser_contract, tmp_path, server, budget=100)[
        WRITER
    ]
    assert "Writing scenarios for a chat agent" in browser_worker.instructions
    assert "Writing scenarios for a browser agent" in browser_worker.instructions
    assert "Writing scenarios for a desktop agent" not in browser_worker.instructions
    assert (
        "This agent acts in a browser. Every scenario must carry a `surface_task`"
        in (browser_worker.instructions)
    )

    desktop_worker = writer_worker(desktop_contract, tmp_path, server, budget=100)[
        WRITER
    ]
    assert "Writing scenarios for a chat agent" in desktop_worker.instructions
    assert "Writing scenarios for a desktop agent" in desktop_worker.instructions
    assert "Writing scenarios for a browser agent" not in desktop_worker.instructions
    assert (
        "This agent acts in a desktop. Every scenario must carry a `surface_task`"
        in (desktop_worker.instructions)
    )


# ---------------------------------------------------------------------------
# Step 4.6: scenario_source._presented carries surface_task when present
# ---------------------------------------------------------------------------


def test_scenario_source_presented_includes_surface_task_only_for_cua(
    tmp_path: Path,
) -> None:
    catalogue = Catalogue(
        sub_goals=[
            SubGoal(
                name="order_approved",
                what="Order status becomes approved in DB",
                check="def check(world, calls):\n    return None\n",
            )
        ]
    )

    chat_scenario = Scenario(
        name="plain_chat_case",
        use_case="Check order status",
        instruction="Ask about order #1001.",
        tests="Verifies chat scenario stays free of surface_task",
        sub_goals=["order_approved"],
    )
    chat_folder = write_folder(chat_scenario, catalogue, tmp_path)
    compiled_chat = load_one(chat_folder)
    assert compiled_chat.surface_task is None
    assert "surface_task" not in compiled_chat.presented
    assert "surface_task" not in compiled_chat.presented_fields
    chat_provision = _provision_payload("run-chat", [compiled_chat])
    assert "surface_task" not in chat_provision["personas"][0]

    surface_task = SurfaceTask(
        category="file_cross_app",
        start_url="http://portal.acme.test/invoices",
        operator_role="Finance Ops Analyst",
        auth_state="cookie_session",
        input_files=[
            SurfaceInputFile(
                name="q3_invoices.csv",
                target="workspace",
                content_description="12 rows with 1 duplicate",
                bytes=512,
                sha256="a" * 64,
            )
        ],
        perturbations=["modal_popup"],
        verifiers=["db", "file", "guard"],
    )
    cua_scenario = Scenario(
        name="cua_reconcile_invoices",
        use_case="Reconcile vendor invoices",
        instruction="Reconcile q3_invoices.csv and upload the cleaned batch.",
        tests="Verifies CUA surface_task appears in presented and provision payload",
        sub_goals=["order_approved"],
        surface_task=surface_task,
    )
    cua_folder = write_folder(cua_scenario, catalogue, tmp_path)
    compiled_cua = load_one(cua_folder)

    expected_dumped = surface_task.model_dump(mode="json", exclude_none=True)
    assert "compiled_from" not in expected_dumped
    assert "ipt_seed" not in expected_dumped
    assert compiled_cua.presented["surface_task"] == expected_dumped
    assert compiled_cua.presented_fields["surface_task"] == expected_dumped

    cua_provision = _provision_payload("run-cua", [compiled_cua])
    assert cua_provision["personas"][0]["surface_task"] == expected_dumped

    # Direct _presented call without surface_task stays unchanged.
    assert "surface_task" not in _presented(
        {"name": "chat", "instruction": "hi"}, scenario_key="chat"
    )
