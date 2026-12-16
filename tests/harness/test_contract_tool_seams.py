"""Regression tests for contract-save tool entrypoint parity with certify_tool_inventory (A36)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from fi.alk.harness.contract import AgentContract
from fi.alk.harness.job import HarnessJob
from fi.alk.harness.runtime_selection import PathLookupsSpent
from fi.alk.harness.save_checker import Mode, Refused, SaveChecker, Saved
from fi.alk.harness.tool_certification import (
    ToolAvailability,
    certification_source,
    certify_tool_inventory,
)
from fi.alk.harness.tools import accept_contract
from fi.alk.harness.understand import reading_settings


def _text(result: dict[str, Any]) -> str:
    return "\n".join(
        block.get("text", "") for block in result.get("content", []) if isinstance(block, dict)
    )


def _base_payload(
    *,
    tools: list[dict[str, Any]],
    tool_entrypoints: list[dict[str, Any]] | None = None,
    modality: str = "chat",
    runtime: dict[str, Any] | None = None,
    workers: list[dict[str, Any]] | None = None,
    environment_needs: list[str] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "agent": "expense-agent",
        "one_liner": "Processes expense reports.",
        "real_use_cases": ["Process submitted expense reports and flag high-value claims."],
        "modality": modality,
        "data_store": {"kind": "none"},
        "tools": tools,
        "tool_entrypoints": tool_entrypoints or [],
        "runtime": runtime
        or {
            "command": ["python", "-m", "uvicorn", "server:app", "--port", "8000"],
            "interface": {
                "kind": "http",
                "protocol": "openai_chat",
                "port": 8000,
                "path": "/v1/chat/completions",
            },
        },
    }
    if workers is not None:
        payload["workers"] = workers
    if environment_needs is not None:
        payload["environment_needs"] = environment_needs
    return payload


def _write_ambient_repo(root: Path) -> Path:
    pkg = root / "expense_agent"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "agent.py").write_text(
        """
def route_by_amount(node_input: dict):
    return node_input

def auto_approve(node_input: dict):
    return {"status": "approved"}

def emit_expense_alert(submitter: str, amount: float):
    return {"status": "alert_emitted"}

def process_decision(node_input: dict):
    return {"status": "done"}
""",
        encoding="utf-8",
    )
    (root / "server.py").write_text("app = object()\n", encoding="utf-8")
    return root


def test_ambient_expense_repro_refuses_missing_tool_entrypoints(tmp_path: Path) -> None:
    repo = _write_ambient_repo(tmp_path / "repo")
    out = tmp_path / "out"
    out.mkdir()
    names = ["auto_approve", "emit_expense_alert", "process_decision", "route_by_amount"]
    payload = _base_payload(
        tools=[{"name": name, "args": [], "returns": "dict"} for name in names],
        tool_entrypoints=[],
    )

    result = accept_contract(payload, out, source_root=repo, require_setup_contract=True)
    assert result.get("is_error") is True
    msg = _text(result)
    for name in names:
        assert f"tool[{name}]:no-entrypoint" in msg
    assert not (out / "contract.json").exists()


def test_duplicate_tool_entrypoints_refused(tmp_path: Path) -> None:
    repo = _write_ambient_repo(tmp_path / "repo")
    out = tmp_path / "out"
    out.mkdir()
    payload = _base_payload(
        tools=[{"name": "emit_expense_alert", "args": ["submitter", "amount"], "returns": "dict"}],
        tool_entrypoints=[
            {
                "tool": "emit_expense_alert",
                "mode": "import",
                "module": "expense_agent.agent",
                "callable": "emit_expense_alert",
            },
            {
                "tool": "emit_expense_alert",
                "mode": "unreachable",
                "module": "expense_agent.agent",
                "callable": "emit_expense_alert",
            },
        ],
    )

    result = accept_contract(payload, out, source_root=repo, require_setup_contract=True)
    assert result.get("is_error") is True
    assert "tool[emit_expense_alert]:several-entrypoints" in _text(result)
    assert not (out / "contract.json").exists()


def test_valid_single_import_entrypoint_saves(tmp_path: Path) -> None:
    repo = _write_ambient_repo(tmp_path / "repo")
    out = tmp_path / "out"
    out.mkdir()
    payload = _base_payload(
        tools=[{"name": "emit_expense_alert", "args": ["submitter", "amount"], "returns": "dict"}],
        tool_entrypoints=[
            {
                "tool": "emit_expense_alert",
                "mode": "import",
                "module": "expense_agent.agent",
                "callable": "emit_expense_alert",
            }
        ],
    )

    result = accept_contract(payload, out, source_root=repo, require_setup_contract=True)
    assert not result.get("is_error")
    assert (out / "contract.json").is_file()


def test_provider_owned_and_non_setup_and_source_free_exemptions(tmp_path: Path) -> None:
    repo = _write_ambient_repo(tmp_path / "repo")
    payload = _base_payload(
        tools=[{"name": "emit_expense_alert", "args": ["submitter", "amount"], "returns": "dict"}],
        tool_entrypoints=[],
    )

    # provider_owned_tools=True saves (Vapi/Retell ENVIRONMENT_BACKED / PROVIDER_IMPORT).
    out1 = tmp_path / "out1"
    out1.mkdir()
    r1 = accept_contract(
        payload,
        out1,
        source_root=repo,
        require_setup_contract=True,
        provider_owned_tools=True,
    )
    assert not r1.get("is_error")

    # require_setup_contract=False saves.
    out2 = tmp_path / "out2"
    out2.mkdir()
    r2 = accept_contract(payload, out2, source_root=repo, require_setup_contract=False)
    assert not r2.get("is_error")

    # source_root=None saves.
    out3 = tmp_path / "out3"
    out3.mkdir()
    r3 = accept_contract(payload, out3, source_root=None, require_setup_contract=True)
    assert not r3.get("is_error")


def test_orphan_entrypoint_without_declared_tool_saves(tmp_path: Path) -> None:
    repo = _write_ambient_repo(tmp_path / "repo")
    out = tmp_path / "out"
    out.mkdir()
    payload = _base_payload(
        tools=[],
        tool_entrypoints=[
            {
                "tool": "emit_expense_alert",
                "mode": "import",
                "module": "expense_agent.agent",
                "callable": "emit_expense_alert",
            }
        ],
    )
    result = accept_contract(payload, out, source_root=repo, require_setup_contract=True)
    assert not result.get("is_error")


def test_path_lookups_spent_does_not_refuse_save(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fi.alk.harness import tool_certification

    repo = _write_ambient_repo(tmp_path / "repo")
    out = tmp_path / "out"
    out.mkdir()
    payload = _base_payload(
        tools=[{"name": "emit_expense_alert", "args": [], "returns": "dict"}],
        tool_entrypoints=[],
    )

    def _boom(*_args: Any, **_kwargs: Any) -> Any:
        raise PathLookupsSpent()

    monkeypatch.setattr(tool_certification, "certify_tool_inventory", _boom)
    result = accept_contract(payload, out, source_root=repo, require_setup_contract=True)
    assert not result.get("is_error")


@pytest.mark.parametrize(
    "case",
    [
        "plain_missing",
        "voice_defined",
        "voice_missing",
        "adk_agent_tool_accepted",
        "adk_agent_tool_also_def_rejected",
        "adk_agent_tool_in_subfolder_accepted",
        "adk_agent_tool_in_sibling_rejected",
        "workers_missing_tool_rejected",
    ],
)
def test_save_gate_matches_certify_tool_inventory_parity(tmp_path: Path, case: str) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "server.py").write_text("app = object()\n", encoding="utf-8")
    subfolder: str | None = None

    if case == "plain_missing":
        (repo / "tools.py").write_text("def lookup(x): return x\n", encoding="utf-8")
        payload = _base_payload(tools=[{"name": "lookup", "args": ["x"], "returns": "str"}])
        expected_refused = True
    elif case == "voice_defined":
        (repo / "worker.py").write_text("def lookup(x): return x\n", encoding="utf-8")
        payload = _base_payload(
            modality="voice",
            tools=[{"name": "lookup", "args": ["x"], "returns": "str"}],
            runtime={"command": ["python", "worker.py"]},
        )
        expected_refused = False
    elif case == "voice_missing":
        (repo / "worker.py").write_text("def other(x): return x\n", encoding="utf-8")
        payload = _base_payload(
            modality="voice",
            tools=[{"name": "lookup", "args": ["x"], "returns": "str"}],
            runtime={"command": ["python", "worker.py"]},
        )
        expected_refused = True
    elif case == "adk_agent_tool_accepted":
        (repo / "agent.py").write_text(
            "from google.adk.tools import AgentTool\n"
            "from google.adk.agents import LlmAgent\n"
            'sub = LlmAgent(name="data_analyst")\n'
            "t = AgentTool(agent=sub)\n",
            encoding="utf-8",
        )
        payload = _base_payload(tools=[{"name": "data_analyst", "args": [], "returns": "str"}])
        expected_refused = False
    elif case == "adk_agent_tool_also_def_rejected":
        (repo / "agent.py").write_text(
            "from google.adk.tools import AgentTool\n"
            "from google.adk.agents import LlmAgent\n"
            "def data_analyst(): return {}\n"
            'sub = LlmAgent(name="data_analyst")\n'
            "t = AgentTool(agent=sub)\n",
            encoding="utf-8",
        )
        payload = _base_payload(tools=[{"name": "data_analyst", "args": [], "returns": "str"}])
        expected_refused = True
    elif case == "adk_agent_tool_in_subfolder_accepted":
        sub_dir = repo / "agents" / "fin"
        sub_dir.mkdir(parents=True)
        (sub_dir / "pyproject.toml").write_text('[project]\nname = "fin"\n', encoding="utf-8")
        (sub_dir / "server.py").write_text("app = object()\n", encoding="utf-8")
        (sub_dir / "agent.py").write_text(
            "from google.adk.tools import AgentTool\n"
            "from google.adk.agents import LlmAgent\n"
            'sub = LlmAgent(name="data_analyst")\n'
            "t = AgentTool(agent=sub)\n",
            encoding="utf-8",
        )
        subfolder = "agents/fin"
        payload = _base_payload(tools=[{"name": "data_analyst", "args": [], "returns": "str"}])
        expected_refused = False
    elif case == "adk_agent_tool_in_sibling_rejected":
        sub_dir = repo / "agents" / "fin"
        sib_dir = repo / "agents" / "other"
        sub_dir.mkdir(parents=True)
        sib_dir.mkdir(parents=True)
        (sub_dir / "pyproject.toml").write_text('[project]\nname = "fin"\n', encoding="utf-8")
        (sub_dir / "server.py").write_text("app = object()\n", encoding="utf-8")
        (sib_dir / "agent.py").write_text(
            "from google.adk.tools import AgentTool\n"
            "from google.adk.agents import LlmAgent\n"
            'sub = LlmAgent(name="data_analyst")\n'
            "t = AgentTool(agent=sub)\n",
            encoding="utf-8",
        )
        subfolder = "agents/fin"
        payload = _base_payload(tools=[{"name": "data_analyst", "args": [], "returns": "str"}])
        expected_refused = True
    else:
        (repo / "agent.py").write_text("def lookup(x): return x\n", encoding="utf-8")
        payload = _base_payload(
            tools=[{"name": "lookup", "args": ["x"], "returns": "str"}],
            workers=[{"id": "w1", "role": "helper", "tools": ["lookup"]}],
        )
        expected_refused = True

    out = tmp_path / "out"
    out.mkdir()
    result = accept_contract(
        payload,
        out,
        source_root=repo,
        require_setup_contract=True,
        subfolder=subfolder,
    )
    save_refused = bool(result.get("is_error"))
    assert save_refused is expected_refused

    # Direct parity assertion against certify_tool_inventory using certification_source.
    contract = AgentContract.model_validate(payload)
    if subfolder and contract.runtime is not None:
        contract = contract.model_copy(
            update={"runtime": contract.runtime.model_copy(update={"source_subfolder": subfolder})}
        )
    scoped = certification_source(contract, repo)
    report = certify_tool_inventory(contract, scoped, external_provider=False, source=scoped)
    certify_rejected = any(
        row.availability is ToolAvailability.REJECTED
        and row.entrypoint_mode in {"missing", "ambiguous"}
        for row in report.tools
    )
    assert save_refused is certify_rejected


@pytest.mark.parametrize("mode", ["thread", "child"])
def test_save_checker_propagates_provider_owned_tools_in_both_modes(
    tmp_path: Path, mode: Mode
) -> None:
    repo = _write_ambient_repo(tmp_path / "repo")
    payload = _base_payload(
        tools=[{"name": "emit_expense_alert", "args": [], "returns": "dict"}],
        tool_entrypoints=[],
    )
    # The agent needs no settings: without an answer the check asks before it saves.
    payload["runtime"]["required_environment"] = {"agent": []}
    checker = SaveChecker(source_root=repo, scan_root=repo, subfolder=None, mode=mode)

    async def _run() -> tuple[Any, Any]:
        try:
            loop = asyncio.get_running_loop()
            refused = await checker.check(
                payload,
                require_setup_contract=True,
                provider_owned_tools=False,
                asked=set(),
                held={},
                deadline=loop.time() + 15.0,
            )
            saved = await checker.check(
                payload,
                require_setup_contract=True,
                provider_owned_tools=True,
                asked=set(),
                held={},
                deadline=loop.time() + 15.0,
            )
            return refused, saved
        finally:
            checker.close()

    refused, saved = asyncio.run(_run())
    assert isinstance(refused, Refused)
    assert "tool[emit_expense_alert]:no-entrypoint" in _text(refused.response)
    assert isinstance(saved, Saved)


def test_voice_without_runtime_allows_missing_but_refuses_duplicate_entrypoints(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "worker.py").write_text("def book(x): return x\n", encoding="utf-8")

    # Missing entrypoint on voice contract with no runtime yet is allowed at save time
    # because runtime repair may later supply runtime.command (enabling runtime_owns_tools).
    out1 = tmp_path / "out1"
    out1.mkdir()
    payload_missing = _base_payload(
        modality="voice",
        tools=[{"name": "book", "args": ["x"], "returns": "str"}],
        tool_entrypoints=[],
    )
    payload_missing.pop("runtime")
    r1 = accept_contract(payload_missing, out1, source_root=repo, require_setup_contract=True)
    assert not r1.get("is_error")

    # Duplicate entrypoints are still refused even when voice runtime is not set yet.
    out2 = tmp_path / "out2"
    out2.mkdir()
    payload_dup = _base_payload(
        modality="voice",
        tools=[{"name": "book", "args": ["x"], "returns": "str"}],
        tool_entrypoints=[
            {"tool": "book", "mode": "import", "module": "worker", "callable": "book"},
            {"tool": "book", "mode": "unreachable", "module": "worker", "callable": "book"},
        ],
    )
    payload_dup.pop("runtime")
    r2 = accept_contract(payload_dup, out2, source_root=repo, require_setup_contract=True)
    assert r2.get("is_error") is True
    assert "tool[book]:several-entrypoints" in _text(r2)


def test_reading_settings_sets_provider_owned_tools_for_vapi_environment_backed() -> None:
    job = HarnessJob.model_validate(
        {
            "job_id": "job-vapi-env",
            "run_id": "run-vapi-env",
            "execution": "hosted",
            "source": {
                "kind": "github",
                "visibility": "public",
                "repository": "acme/agent",
                "commit_sha": "a" * 40,
            },
            "runtime": {"isolation": "dedicated_vm"},
            "agent": {"connector": "vapi", "mode": "environment_backed"},
            "metadata": {"generic_harness_v1": True},
        }
    )
    settings = reading_settings(job)
    assert settings["require_setup_contract"] is True
    assert settings["provider_owned_tools"] is True


def test_javascript_runtime_owned_tools_allows_missing_but_refuses_duplicates(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "worker.ts").write_text("export function book(x: string) { return x; }\n", encoding="utf-8")
    (repo / "server.ts").write_text("export const app = {};\n", encoding="utf-8")

    # Node/TS voice worker owns its tools: missing entrypoints are not refused as not-in-source
    # because defined_tool_names only scans Python source.
    out1 = tmp_path / "out1"
    out1.mkdir()
    voice_missing = _base_payload(
        modality="voice",
        tools=[{"name": "book", "args": ["x"], "returns": "str"}],
        tool_entrypoints=[],
        runtime={"language": "typescript", "command": ["node", "worker.ts"]},
    )
    r1 = accept_contract(voice_missing, out1, source_root=repo, require_setup_contract=True)
    assert not r1.get("is_error")

    # Duplicate entrypoints on the same JS voice worker are still refused.
    out2 = tmp_path / "out2"
    out2.mkdir()
    voice_dup = _base_payload(
        modality="voice",
        tools=[{"name": "book", "args": ["x"], "returns": "str"}],
        tool_entrypoints=[
            {"tool": "book", "mode": "unreachable", "module": "worker.ts", "callable": "book"},
            {"tool": "book", "mode": "service", "endpoint": "/book", "method": "POST"},
        ],
        runtime={"language": "typescript", "command": ["node", "worker.ts"]},
    )
    r2 = accept_contract(voice_dup, out2, source_root=repo, require_setup_contract=True)
    assert r2.get("is_error") is True
    assert "tool[book]:several-entrypoints" in _text(r2)

    # TS browser agent also has runtime_owns_tools=True and saves without missing-tool refusal.
    out3 = tmp_path / "out3"
    out3.mkdir()
    browser_missing = _base_payload(
        modality="chat",
        tools=[{"name": "click_order", "args": [], "returns": "str"}],
        tool_entrypoints=[],
        environment_needs=["browser"],
        runtime={
            "language": "typescript",
            "command": ["node", "server.ts"],
            "interface": {
                "kind": "http",
                "protocol": "openai_chat",
                "port": 8000,
                "path": "/v1/chat/completions",
            },
        },
    )
    browser_missing["surface"] = {
        "sites": [
            {
                "name": "Acme Portal",
                "purpose": "Manage orders",
                "host": "portal.acme.test",
                "mode": "simulated",
                "key_flows": ["approve_order"],
            }
        ],
        "desktop_apps": [],
        "collateral_kinds": [],
    }
    r3 = accept_contract(browser_missing, out3, source_root=repo, require_setup_contract=True)
    assert not r3.get("is_error")

    # Plain Node/TS chat agent (not runtime_owns_tools) still refuses missing tool_entrypoints.
    out4 = tmp_path / "out4"
    out4.mkdir()
    chat_missing = _base_payload(
        modality="chat",
        tools=[{"name": "book", "args": ["x"], "returns": "str"}],
        tool_entrypoints=[],
        runtime={
            "language": "typescript",
            "command": ["node", "server.ts"],
            "interface": {
                "kind": "http",
                "protocol": "openai_chat",
                "port": 8000,
                "path": "/v1/chat/completions",
            },
        },
    )
    r4 = accept_contract(chat_missing, out4, source_root=repo, require_setup_contract=True)
    assert r4.get("is_error") is True
    assert "tool[book]:no-entrypoint" in _text(r4)


def test_source_walk_prunes_node_modules_and_honors_path_lookup_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fi.alk.harness import runtime_selection

    repo = _write_ambient_repo(tmp_path / "repo")
    # Populate an ignored node_modules tree that would blow a small lookup budget if descended.
    nm = repo / "node_modules"
    for i in range(40):
        pkg = nm / f"pkg_{i}"
        pkg.mkdir(parents=True)
        (pkg / "index.py").write_text("def emit_expense_alert(): return {}\n", encoding="utf-8")

    payload = _base_payload(
        tools=[{"name": "emit_expense_alert", "args": [], "returns": "dict"}],
        tool_entrypoints=[],
    )

    # With node_modules pruned, a modest budget is enough to finish the check and refuse.
    monkeypatch.setattr(runtime_selection, "_SAVE_PATH_LOOKUPS", 300)
    out1 = tmp_path / "out1"
    out1.mkdir()
    r1 = accept_contract(payload, out1, source_root=repo, require_setup_contract=True)
    assert r1.get("is_error") is True
    assert "tool[emit_expense_alert]:no-entrypoint" in _text(r1)

    # When actual agent directories exceed the budget, PathLookupsSpent lets the save through.
    for i in range(40):
        sub = repo / "extra" / f"dir_{i}"
        sub.mkdir(parents=True)
        (sub / "mod.py").write_text("x = 1\n", encoding="utf-8")
    monkeypatch.setattr(runtime_selection, "_SAVE_PATH_LOOKUPS", 120)
    out2 = tmp_path / "out2"
    out2.mkdir()
    r2 = accept_contract(payload, out2, source_root=repo, require_setup_contract=True)
    assert not r2.get("is_error")


def _declare_tool_from_suite(
    contract: AgentContract,
    out: Path,
    source_root: Path,
    *,
    require_tool_entrypoints: bool,
) -> Any:
    from fi.alk.harness.builder import suite_server

    server = suite_server(
        out,
        [],
        contract=contract,
        source_root=source_root,
        require_tool_entrypoints=require_tool_entrypoints,
    )
    return next(one for one in server.tools if one.name == "declare_tool")


def test_declare_tool_refuses_missing_entrypoint_when_required(tmp_path: Path) -> None:
    """Reproduces aad6eab3: declare_tool adding emit_expense_alert without tool_entrypoint."""
    repo = _write_ambient_repo(tmp_path / "repo")
    out = tmp_path / "out"
    out.mkdir()
    contract = AgentContract.model_validate(_base_payload(tools=[], tool_entrypoints=[]))
    declare = _declare_tool_from_suite(contract, out, repo, require_tool_entrypoints=True)

    result = asyncio.run(
        declare.handler(
            {
                "name": "emit_expense_alert",
                "description": "Emits an expense alert.",
                "args": ["submitter", "amount"],
                "evidence_file": "expense_agent/agent.py",
                "evidence_quote": "def emit_expense_alert(submitter: str, amount: float):",
                "why": "Agent invokes emit_expense_alert on high-value claims.",
            }
        )
    )
    assert result.get("is_error") is True
    msg = _text(result)
    assert "tool[emit_expense_alert]:no-entrypoint" in msg
    assert "declare_tool's tool_entrypoint" in msg
    assert "emit_expense_alert" not in contract.tool_names()
    assert not (out / "contract.json").exists()


def test_declare_tool_with_import_entrypoint_saves_it(tmp_path: Path) -> None:
    repo = _write_ambient_repo(tmp_path / "repo")
    out = tmp_path / "out"
    out.mkdir()
    contract = AgentContract.model_validate(_base_payload(tools=[], tool_entrypoints=[]))
    declare = _declare_tool_from_suite(contract, out, repo, require_tool_entrypoints=True)

    result = asyncio.run(
        declare.handler(
            {
                "name": "emit_expense_alert",
                "description": "Emits an expense alert.",
                "args": ["submitter", "amount"],
                "tool_entrypoint": {
                    "mode": "import",
                    "module": "expense_agent.agent",
                    "callable": "emit_expense_alert",
                },
                "evidence_file": "expense_agent/agent.py",
                "evidence_quote": "def emit_expense_alert(submitter: str, amount: float):",
                "why": "Agent invokes emit_expense_alert on high-value claims.",
            }
        )
    )
    assert not result.get("is_error")
    assert "emit_expense_alert" in contract.tool_names()
    saved_entries = [e for e in contract.tool_entrypoints if e.tool == "emit_expense_alert"]
    assert len(saved_entries) == 1
    assert saved_entries[0].mode == "import"
    assert saved_entries[0].module == "expense_agent.agent"
    assert saved_entries[0].callable == "emit_expense_alert"
    reloaded = AgentContract.model_validate_json((out / "contract.json").read_text(encoding="utf-8"))
    assert len([e for e in reloaded.tool_entrypoints if e.tool == "emit_expense_alert"]) == 1


def test_declare_tool_refuses_path_shaped_module(tmp_path: Path) -> None:
    repo = _write_ambient_repo(tmp_path / "repo")
    out = tmp_path / "out"
    out.mkdir()
    contract = AgentContract.model_validate(_base_payload(tools=[], tool_entrypoints=[]))
    declare = _declare_tool_from_suite(contract, out, repo, require_tool_entrypoints=True)

    result = asyncio.run(
        declare.handler(
            {
                "name": "emit_expense_alert",
                "description": "Emits an expense alert.",
                "args": ["submitter", "amount"],
                "tool_entrypoint": {
                    "mode": "import",
                    "module": "expense_agent/agent.py",
                    "callable": "emit_expense_alert",
                },
                "evidence_file": "expense_agent/agent.py",
                "evidence_quote": "def emit_expense_alert(submitter: str, amount: float):",
                "why": "Agent invokes emit_expense_alert on high-value claims.",
            }
        )
    )
    assert result.get("is_error") is True
    assert "module-not-dotted-identifier" in _text(result)
    assert "emit_expense_alert" not in contract.tool_names()


def test_declare_tool_rewrites_module_to_workdir_import(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    svc = repo / "svc"
    svc.mkdir(parents=True)
    (svc / "agent.py").write_text(
        "def emit_expense_alert(submitter: str, amount: float):\n    return {'ok': True}\n",
        encoding="utf-8",
    )
    (svc / "server.py").write_text("app = object()\n", encoding="utf-8")
    out = tmp_path / "out"
    out.mkdir()
    payload = _base_payload(
        tools=[],
        tool_entrypoints=[],
        runtime={
            "workdir": "svc",
            "source_subfolder": "svc",
            "command": ["python", "-m", "uvicorn", "server:app", "--port", "8000"],
            "interface": {
                "kind": "http",
                "protocol": "openai_chat",
                "port": 8000,
                "path": "/v1/chat/completions",
            },
        },
    )
    contract = AgentContract.model_validate(payload)
    declare = _declare_tool_from_suite(contract, out, repo, require_tool_entrypoints=True)

    result = asyncio.run(
        declare.handler(
            {
                "name": "emit_expense_alert",
                "description": "Emits an expense alert.",
                "args": ["submitter", "amount"],
                "tool_entrypoint": {
                    "mode": "import",
                    "module": "svc.agent",
                    "callable": "emit_expense_alert",
                },
                "evidence_file": "svc/agent.py",
                "evidence_quote": "def emit_expense_alert(submitter: str, amount: float):",
                "why": "Agent runs from svc workdir.",
            }
        )
    )
    assert not result.get("is_error")
    entry = next(e for e in contract.tool_entrypoints if e.tool == "emit_expense_alert")
    assert entry.module == "agent"


def test_declare_tool_keeps_unreachable_module_without_subfolder_matching_submit_contract(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    svc = repo / "svc"
    svc.mkdir(parents=True)
    (svc / "agent.py").write_text(
        "def emit_expense_alert(submitter: str, amount: float):\n    return {'ok': True}\n",
        encoding="utf-8",
    )
    (svc / "server.py").write_text("app = object()\n", encoding="utf-8")
    out = tmp_path / "out"
    out.mkdir()
    payload = _base_payload(
        tools=[],
        tool_entrypoints=[],
        runtime={
            "workdir": "svc",
            "command": ["python", "-m", "uvicorn", "server:app", "--port", "8000"],
            "interface": {
                "kind": "http",
                "protocol": "openai_chat",
                "port": 8000,
                "path": "/v1/chat/completions",
            },
        },
    )
    contract = AgentContract.model_validate(payload)
    declare = _declare_tool_from_suite(contract, out, repo, require_tool_entrypoints=True)

    result = asyncio.run(
        declare.handler(
            {
                "name": "emit_expense_alert",
                "description": "Emits an expense alert.",
                "args": ["submitter", "amount"],
                "tool_entrypoint": {
                    "mode": "unreachable",
                    "module": "svc.agent",
                    "callable": "emit_expense_alert",
                },
                "evidence_file": "svc/agent.py",
                "evidence_quote": "def emit_expense_alert(submitter: str, amount: float):",
                "why": "No subfolder configured; module must stay svc.agent as in submit_contract.",
            }
        )
    )
    assert not result.get("is_error")
    entry = next(e for e in contract.tool_entrypoints if e.tool == "emit_expense_alert")
    assert entry.module == "svc.agent"


def test_declare_tool_entrypoint_replaces_stale_entry(tmp_path: Path) -> None:
    repo = _write_ambient_repo(tmp_path / "repo")
    out = tmp_path / "out"
    out.mkdir()
    contract = AgentContract.model_validate(
        _base_payload(
            tools=[],
            tool_entrypoints=[
                {
                    "tool": "emit_expense_alert",
                    "mode": "unreachable",
                    "notes": "stale placeholder",
                }
            ],
        )
    )
    declare = _declare_tool_from_suite(contract, out, repo, require_tool_entrypoints=True)

    result = asyncio.run(
        declare.handler(
            {
                "name": "emit_expense_alert",
                "description": "Emits an expense alert.",
                "args": ["submitter", "amount"],
                "tool_entrypoint": {
                    "mode": "import",
                    "module": "expense_agent.agent",
                    "callable": "emit_expense_alert",
                },
                "evidence_file": "expense_agent/agent.py",
                "evidence_quote": "def emit_expense_alert(submitter: str, amount: float):",
                "why": "Replace stale orphan entrypoint.",
            }
        )
    )
    assert not result.get("is_error")
    saved = [e for e in contract.tool_entrypoints if e.tool == "emit_expense_alert"]
    assert len(saved) == 1
    assert saved[0].mode == "import"
    assert saved[0].module == "expense_agent.agent"


def test_declare_tool_ignores_other_tools_missing_entrypoints(tmp_path: Path) -> None:
    repo = _write_ambient_repo(tmp_path / "repo")
    out = tmp_path / "out"
    out.mkdir()
    contract = AgentContract.model_validate(
        _base_payload(
            tools=[{"name": "auto_approve", "args": [], "returns": "dict"}],
            tool_entrypoints=[],
        )
    )
    declare = _declare_tool_from_suite(contract, out, repo, require_tool_entrypoints=True)

    result = asyncio.run(
        declare.handler(
            {
                "name": "emit_expense_alert",
                "description": "Emits an expense alert.",
                "args": ["submitter", "amount"],
                "tool_entrypoint": {
                    "mode": "import",
                    "module": "expense_agent.agent",
                    "callable": "emit_expense_alert",
                },
                "evidence_file": "expense_agent/agent.py",
                "evidence_quote": "def emit_expense_alert(submitter: str, amount: float):",
                "why": "Declare emit_expense_alert with its own entrypoint.",
            }
        )
    )
    assert not result.get("is_error")
    assert "emit_expense_alert" in contract.tool_names()


def test_declare_tool_exempt_when_not_required(tmp_path: Path) -> None:
    repo = _write_ambient_repo(tmp_path / "repo")
    out = tmp_path / "out"
    out.mkdir()
    contract = AgentContract.model_validate(_base_payload(tools=[], tool_entrypoints=[]))
    declare = _declare_tool_from_suite(contract, out, repo, require_tool_entrypoints=False)

    result = asyncio.run(
        declare.handler(
            {
                "name": "emit_expense_alert",
                "description": "Emits an expense alert.",
                "args": ["submitter", "amount"],
                "evidence_file": "expense_agent/agent.py",
                "evidence_quote": "def emit_expense_alert(submitter: str, amount: float):",
                "why": "Provider-owned or non-setup contract.",
            }
        )
    )
    assert not result.get("is_error")
    assert "emit_expense_alert" in contract.tool_names()


def test_open_built_flags_tool_entrypoints_from_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from fi.alk.harness import builder as builder_mod
    from fi.alk.harness.hosted_chat_entrypoint import HostedChatRuntime

    captured: list[bool] = []

    def _fake_open_builder(*_args: Any, **kwargs: Any) -> Any:
        captured.append(bool(kwargs.get("require_tool_entrypoints")))
        return SimpleNamespace(tool_progress_at=None)

    monkeypatch.setattr(builder_mod, "open_builder", _fake_open_builder)

    source = _write_ambient_repo(tmp_path / "src")
    ws = tmp_path / "ws"
    ws.mkdir()
    contract = AgentContract.model_validate(_base_payload(tools=[], tool_entrypoints=[]))

    def _runtime_for(job_payload: dict[str, Any]) -> HostedChatRuntime:
        rt = object.__new__(HostedChatRuntime)
        rt.job = job_payload
        rt.source = source
        rt.workspace = ws
        rt._nudge = None
        rt.reviewed = None
        rt._control_only = lambda: False
        rt._builder_platform_server = lambda: None
        rt._world_servers = lambda _c, _cat: {}
        rt._cast_servers = lambda _c: {}
        rt._ask = None
        rt._hosted_prompt = lambda: ""
        rt._agent = lambda: object()
        rt._probe_target = None
        rt._provider_proof = None
        rt._postgres_proof = None
        rt._removed_with_key = None
        rt._tab_status = None
        rt._make_progress_bridge = None

        def _forbid_provider_profile(_job: Any) -> Any:
            raise AssertionError("_open_built must not fetch provider profile")

        rt._provider_profile = _forbid_provider_profile
        return rt

    base_job = {
        "job_id": "job-1",
        "run_id": "run-1",
        "execution": "hosted",
        "source": {
            "kind": "github",
            "visibility": "public",
            "repository": "acme/agent",
            "commit_sha": "a" * 40,
        },
        "runtime": {"isolation": "dedicated_vm"},
        "agent": {"connector": "auto"},
        "metadata": {"generic_harness_v1": True},
    }
    _runtime_for(base_job)._open_built(contract, overview={})

    archive_job = {
        **base_job,
        "metadata": {"generic_harness_v1": True, "source_kind": "archive"},
    }
    _runtime_for(archive_job)._open_built(contract, overview={})

    spec_job = {
        **base_job,
        "metadata": {"generic_harness_v1": True, "source_kind": "spec"},
    }
    _runtime_for(spec_job)._open_built(contract, overview={})

    vapi_job = {
        **base_job,
        "agent": {"connector": "vapi", "mode": "environment_backed"},
    }
    _runtime_for(vapi_job)._open_built(contract, overview={})

    provider_job = {
        **base_job,
        "source": {"kind": "provider"},
        "agent": {"connector": "vapi", "mode": "connect_only"},
    }
    _runtime_for(provider_job)._open_built(contract, overview={})

    phone_provider_job = {
        **base_job,
        "source": {"kind": "provider"},
        "agent": {"connector": "phone", "mode": "connect_only"},
    }
    _runtime_for(phone_provider_job)._open_built(contract, overview={})

    assert captured == [True, True, False, False, False, False]


def test_open_built_hands_the_world_and_scenario_tools_one_catalogue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from fi.alk.harness import builder as builder_mod
    from fi.alk.harness.hosted_chat_entrypoint import HostedChatRuntime

    to_scenarios: list[Any] = []
    to_world: list[Any] = []

    def _fake_open_builder(*_args: Any, **kwargs: Any) -> Any:
        to_scenarios.append(kwargs.get("catalogue"))
        return SimpleNamespace(tool_progress_at=None)

    monkeypatch.setattr(builder_mod, "open_builder", _fake_open_builder)
    ws = tmp_path / "ws"
    ws.mkdir()
    rt = object.__new__(HostedChatRuntime)
    rt.job = {
        "job_id": "job-1",
        "run_id": "run-1",
        "execution": "hosted",
        "source": {
            "kind": "github",
            "visibility": "public",
            "repository": "acme/agent",
            "commit_sha": "a" * 40,
        },
        "runtime": {"isolation": "dedicated_vm"},
        "agent": {"connector": "auto"},
        "metadata": {"generic_harness_v1": True},
    }
    rt.source = _write_ambient_repo(tmp_path / "src")
    rt.workspace = ws
    rt._nudge = None
    rt.reviewed = None
    # Control-only sessions hold the world tools beside the scenario tools.
    rt._control_only = lambda: True
    rt._builder_platform_server = lambda: None
    rt._world_servers = lambda _c, catalogue: to_world.append(catalogue) or {}
    rt._cast_servers = lambda _c: {}
    rt._ask = None
    rt._hosted_prompt = lambda: ""
    rt._removed_with_key = None
    rt._tab_status = None
    rt._make_progress_bridge = None
    contract = AgentContract.model_validate(_base_payload(tools=[], tool_entrypoints=[]))

    rt._open_built(contract, overview={})

    assert len(to_world) == 1 and to_world[0] is not None
    assert len(to_scenarios) == 1 and to_scenarios[0] is to_world[0]


def test_declare_tool_restores_tool_entrypoints_when_contract_validation_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fi.alk.harness import contract as contract_mod

    repo = _write_ambient_repo(tmp_path / "repo")
    out = tmp_path / "out"
    out.mkdir()
    existing = [
        {
            "tool": "auto_approve",
            "mode": "import",
            "module": "expense_agent.agent",
            "callable": "auto_approve",
        }
    ]
    contract = AgentContract.model_validate(
        _base_payload(
            tools=[{"name": "auto_approve", "args": [], "returns": "dict"}],
            tool_entrypoints=existing,
        )
    )
    declare = _declare_tool_from_suite(
        contract, out, repo, require_tool_entrypoints=True
    )
    monkeypatch.setattr(
        contract_mod, "validate_contract", lambda _c, saved=None: ["synthetic-invalid"]
    )

    result = asyncio.run(
        declare.handler(
            {
                "name": "emit_expense_alert",
                "description": "Emits an expense alert.",
                "args": ["submitter", "amount"],
                "tool_entrypoint": {
                    "mode": "import",
                    "module": "expense_agent.agent",
                    "callable": "emit_expense_alert",
                },
                "evidence_file": "expense_agent/agent.py",
                "evidence_quote": "def emit_expense_alert(submitter: str, amount: float):",
                "why": "Should roll back on validation failure.",
            }
        )
    )
    assert result.get("is_error") is True
    assert "synthetic-invalid" in _text(result)
    assert [e.tool for e in contract.tool_entrypoints] == ["auto_approve"]
    assert "emit_expense_alert" not in contract.tool_names()
    assert contract.amendments == []
    assert not (out / "contract.json").exists()


def test_declare_tool_rejects_non_dict_tool_entrypoint(tmp_path: Path) -> None:
    repo = _write_ambient_repo(tmp_path / "repo")
    out = tmp_path / "out"
    out.mkdir()
    contract = AgentContract.model_validate(_base_payload(tools=[], tool_entrypoints=[]))
    declare = _declare_tool_from_suite(contract, out, repo, require_tool_entrypoints=True)

    result = asyncio.run(
        declare.handler(
            {
                "name": "emit_expense_alert",
                "description": "Emits an expense alert.",
                "args": ["submitter", "amount"],
                "tool_entrypoint": "expense_agent.agent:emit_expense_alert",
                "evidence_file": "expense_agent/agent.py",
                "evidence_quote": "def emit_expense_alert(submitter: str, amount: float):",
                "why": "Wrong shape for tool_entrypoint.",
            }
        )
    )
    assert result.get("is_error") is True
    assert "tool_entrypoint must be an object" in _text(result)
    assert "emit_expense_alert" not in contract.tool_names()


def test_declare_tool_runtime_owned_not_in_source_omits_entrypoint_hint(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "worker.py").write_text(
        "# mentions lookup_alias in comment only\ndef real_lookup(x):\n    return x\n",
        encoding="utf-8",
    )
    out = tmp_path / "out"
    out.mkdir()
    contract = AgentContract.model_validate(
        _base_payload(
            modality="voice",
            tools=[],
            tool_entrypoints=[],
            runtime={"command": ["python", "worker.py"]},
        )
    )
    declare = _declare_tool_from_suite(contract, out, repo, require_tool_entrypoints=True)

    result = asyncio.run(
        declare.handler(
            {
                "name": "lookup_alias",
                "description": "Look up a record.",
                "args": ["x"],
                "evidence_file": "worker.py",
                "evidence_quote": "# mentions lookup_alias in comment only",
                "why": "Wrong name not defined in source.",
            }
        )
    )
    assert result.get("is_error") is True
    msg = _text(result)
    assert "tool[lookup_alias]:not-in-source" in msg
    assert "declare_tool's tool_entrypoint" not in msg
    assert "lookup_alias" not in contract.tool_names()


def test_declare_tool_omitting_entrypoint_keeps_existing_orphan_entry(tmp_path: Path) -> None:
    repo = _write_ambient_repo(tmp_path / "repo")
    out = tmp_path / "out"
    out.mkdir()
    contract = AgentContract.model_validate(
        _base_payload(
            tools=[],
            tool_entrypoints=[
                {
                    "tool": "emit_expense_alert",
                    "mode": "import",
                    "module": "expense_agent.agent",
                    "callable": "emit_expense_alert",
                }
            ],
        )
    )
    declare = _declare_tool_from_suite(contract, out, repo, require_tool_entrypoints=True)

    result = asyncio.run(
        declare.handler(
            {
                "name": "emit_expense_alert",
                "description": "Emits an expense alert.",
                "args": ["submitter", "amount"],
                "evidence_file": "expense_agent/agent.py",
                "evidence_quote": "def emit_expense_alert(submitter: str, amount: float):",
                "why": "Re-declare tool whose orphan entrypoint already exists.",
            }
        )
    )
    assert not result.get("is_error")
    saved = [e for e in contract.tool_entrypoints if e.tool == "emit_expense_alert"]
    assert len(saved) == 1
    assert saved[0].mode == "import"
    assert saved[0].module == "expense_agent.agent"


def test_declare_tool_refuses_when_subfolder_rewrite_spends_lookup_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fi.alk.harness import tools as tools_mod

    repo = tmp_path / "repo"
    svc = repo / "svc"
    svc.mkdir(parents=True)
    (svc / "agent.py").write_text(
        "def emit_expense_alert(submitter: str, amount: float):\n    return {'ok': True}\n",
        encoding="utf-8",
    )
    (svc / "server.py").write_text("app = object()\n", encoding="utf-8")
    out = tmp_path / "out"
    out.mkdir()
    contract = AgentContract.model_validate(
        _base_payload(
            tools=[],
            tool_entrypoints=[],
            runtime={
                "workdir": "svc",
                "source_subfolder": "svc",
                "command": ["python", "-m", "uvicorn", "server:app", "--port", "8000"],
                "interface": {
                    "kind": "http",
                    "protocol": "openai_chat",
                    "port": 8000,
                    "path": "/v1/chat/completions",
                },
            },
        )
    )
    declare = _declare_tool_from_suite(contract, out, repo, require_tool_entrypoints=True)

    def _exhaust(*_args: Any, **_kwargs: Any) -> Any:
        raise PathLookupsSpent()

    monkeypatch.setattr(tools_mod, "_modules_as_the_process_imports_them", _exhaust)

    result = asyncio.run(
        declare.handler(
            {
                "name": "emit_expense_alert",
                "description": "Emits an expense alert.",
                "args": ["submitter", "amount"],
                "tool_entrypoint": {
                    "mode": "import",
                    "module": "svc.agent",
                    "callable": "emit_expense_alert",
                },
                "evidence_file": "svc/agent.py",
                "evidence_quote": "def emit_expense_alert(submitter: str, amount: float):",
                "why": "Budget exhausted during module rewrite.",
            }
        )
    )
    assert result.get("is_error") is True
    assert "emit_expense_alert" not in contract.tool_names()
    assert not (out / "contract.json").exists()


def test_declare_tool_schema_omits_redundant_tool_key(tmp_path: Path) -> None:
    repo = _write_ambient_repo(tmp_path / "repo")
    out = tmp_path / "out"
    out.mkdir()
    contract = AgentContract.model_validate(_base_payload(tools=[], tool_entrypoints=[]))
    declare = _declare_tool_from_suite(contract, out, repo, require_tool_entrypoints=True)
    entry_props = declare.input_schema["properties"]["tool_entrypoint"]["properties"]
    assert "tool" not in entry_props
    assert {"mode", "module", "callable", "factory", "service", "endpoint"} <= set(entry_props)
