from __future__ import annotations

from pathlib import Path

import pytest

from fi.alk.harness import live_proof
from fi.alk.harness.contract import AgentContract
from fi.alk.harness.process_runtime import RuntimeEndpoint
from fi.alk.harness.tool_certification import (
    ToolAvailability,
    ToolCertification,
    ToolCertificationReport,
    ToolProbeMode,
    certify_tool_inventory,
    drivable_tools,
)


def _contract(*, mode: str = "import") -> AgentContract:
    return AgentContract.model_validate(
        {
            "agent": "test",
            "real_use_cases": ["inspect status"],
            "tools": [{"name": "check_status", "args": ["id"]}],
            "tool_entrypoints": [
                {
                    "tool": "check_status",
                    "mode": mode,
                    "module": "agent",
                    "callable": "check_status",
                    "factory": "Agent()" if mode == "construct" else "",
                    "endpoint": "/status" if mode == "service" else "",
                }
            ],
        }
    )


def test_compiled_handler_is_certified_and_report_is_stable(tmp_path: Path) -> None:
    handlers = tmp_path / "handlers"
    handlers.mkdir()
    (handlers / "check_status.py").write_text("pass\n", encoding="utf-8")

    first = certify_tool_inventory(_contract(), tmp_path, external_provider=False)
    second = certify_tool_inventory(_contract(), tmp_path, external_provider=False)

    assert first == second
    assert first.certified_or_runtime_only == first.total == 1
    assert first.tools[0].availability is ToolAvailability.CERTIFIED


def test_missing_implementation_and_orphan_entrypoint_are_rejected(tmp_path: Path) -> None:
    payload = _contract().model_dump(mode="python")
    payload["tool_entrypoints"].append(
        {"tool": "invented", "mode": "service", "endpoint": "/x"}
    )
    contract = AgentContract.model_validate(payload)
    report = certify_tool_inventory(contract, tmp_path, external_provider=False)

    assert report.certified_or_runtime_only == 0
    assert {item.availability for item in report.tools} == {ToolAvailability.REJECTED}


def test_external_provider_tools_are_explicitly_runtime_only(tmp_path: Path) -> None:
    report = certify_tool_inventory(_contract(), tmp_path, external_provider=True)

    assert report.certified_or_runtime_only == report.total == 1
    assert report.tools[0].availability is ToolAvailability.RUNTIME_ONLY


def _voice(tools: list[str], entries: list[dict], *, modality: str = "voice"):
    """A nudge-rebuilt contract: the first build's entrypoints, tools added since without one."""
    return AgentContract.model_validate(
        {
            "agent": "rides",
            "modality": modality,
            "real_use_cases": ["book a ride"],
            "runtime": {"language": "python", "command": ["python", "agent.py"]},
            "tools": [{"name": name} for name in tools],
            "tool_entrypoints": entries,
        }
    )


def _source(tmp_path: Path) -> Path:
    source = tmp_path / "source"
    (source / "agent").mkdir(parents=True)
    (source / "tests").mkdir()
    (source / "agent" / "ride_agent.py").write_text(
        "class RideAgent:\n"
        "    @function_tool()\n"
        "    async def search_places(self, text): ...\n"
        "    @function_tool(name='send_otp')\n"
        "    async def _send(self): ...\n",
        encoding="utf-8",
    )
    (source / "tests" / "test_rides.py").write_text(
        "def cancel_ride():\n    pass\n", encoding="utf-8"
    )
    return source


def test_a_voice_worker_runs_rebuilt_tools_its_source_defines(tmp_path: Path) -> None:
    contract = _voice(
        ["book_ride", "search_places", "send_otp"],
        [{"tool": "book_ride", "mode": "service", "endpoint": "book_ride"}],
    )

    report = certify_tool_inventory(
        contract, tmp_path, external_provider=False, source=_source(tmp_path)
    )

    assert report.certified_or_runtime_only == report.total == 3
    runtime = {item.tool: item.entrypoint_mode for item in report.tools}
    assert runtime == {
        "book_ride": "service",
        "search_places": "runtime",
        "send_otp": "runtime",
    }


def test_a_tool_the_runs_source_does_not_define_is_rejected_by_name(
    tmp_path: Path,
) -> None:
    contract = _voice(["search_places", "cancel_ride"], [])

    report = certify_tool_inventory(
        contract, tmp_path, external_provider=False, source=_source(tmp_path)
    )

    rejected = {
        item.tool: item.reason
        for item in report.tools
        if item.availability is ToolAvailability.REJECTED
    }
    assert rejected == {"cancel_ride": "the submitted source defines no cancel_ride"}


def test_tools_without_an_entrypoint_stay_rejected_outside_a_voice_worker(
    tmp_path: Path,
) -> None:
    chat = _voice(["search_places"], [], modality="chat")
    source = _source(tmp_path)

    for report in (
        certify_tool_inventory(chat, tmp_path, external_provider=False, source=source),
        certify_tool_inventory(
            _voice(["search_places"], []), tmp_path, external_provider=False
        ),
    ):
        assert report.tools[0].availability is ToolAvailability.REJECTED
        assert report.tools[0].entrypoint_mode == "missing"


def test_a_contract_with_every_entrypoint_certifies_the_same_with_its_source(
    tmp_path: Path,
) -> None:
    contract = _voice(
        ["book_ride"], [{"tool": "book_ride", "mode": "service", "endpoint": "book_ride"}]
    )

    assert certify_tool_inventory(
        contract, tmp_path, external_provider=False, source=_source(tmp_path)
    ) == certify_tool_inventory(contract, tmp_path, external_provider=False)


def test_named_service_without_per_tool_path_is_runtime_only(tmp_path: Path) -> None:
    payload = _contract(mode="service").model_dump(mode="python")
    payload["tool_entrypoints"][0]["endpoint"] = ""
    payload["tool_entrypoints"][0]["service"] = "remote-mcp"

    report = certify_tool_inventory(
        AgentContract.model_validate(payload), tmp_path, external_provider=False
    )

    assert report.certified_or_runtime_only == report.total == 1
    assert report.tools[0].availability is ToolAvailability.RUNTIME_ONLY


def test_native_tools_validate_declarations_without_claiming_execution(tmp_path):
    from fi.alk.harness.tool_certification import ToolProbeMode
    (tmp_path / "handlers").mkdir()
    (tmp_path / "handlers/check_status.py").write_text("raise AssertionError('must not execute')\n")
    for mode in ("import", "construct", "service"):
        report = certify_tool_inventory(
            _contract(mode=mode), tmp_path, external_provider=False,
            native_observation=True,
        )
        item, = report.tools
        assert item.availability is ToolAvailability.RUNTIME_ONLY
        assert item.probe_mode is ToolProbeMode.RUNTIME_ONLY
        assert item.schema_validated
        assert not item.implementation_validated
    payload = _contract().model_dump(mode="python")
    payload["tool_entrypoints"] = []
    report = certify_tool_inventory(
        AgentContract.model_validate(payload), tmp_path, external_provider=False,
        native_observation=True,
    )
    assert report.tools[0].availability is ToolAvailability.REJECTED


def test_native_incomplete_and_ambiguous_declarations_are_rejected(tmp_path):
    for mode, field in (("import", "module"), ("construct", "factory"), ("service", "endpoint")):
        payload = _contract(mode=mode).model_dump(mode="python")
        payload["tool_entrypoints"][0][field] = ""
        report = certify_tool_inventory(
            AgentContract.model_validate(payload), tmp_path, external_provider=False,
            native_observation=True,
        )
        assert report.tools[0].availability is ToolAvailability.REJECTED
    payload = _contract().model_dump(mode="python")
    payload["tool_entrypoints"] *= 2
    report = certify_tool_inventory(
        AgentContract.model_validate(payload), tmp_path, external_provider=False,
        native_observation=True,
    )
    assert report.tools[0].availability is ToolAvailability.REJECTED


# As a LangGraph async deep agents build authored them: the framework's own background-job tools, imported from the
# installed package, listed as the agent's tools beside two workers.
_ASYNC_JOB_TOOLS = (
    "launch_async_subagent",
    "check_async_subagent",
    "update_async_subagent",
    "cancel_async_subagent",
    "list_async_subagent_jobs",
)


def _async_deep_agents(*extra_tools: dict, extra_entries: tuple[dict, ...] = ()) -> AgentContract:
    return AgentContract.model_validate(
        {
            "agent": "supervisor",
            "real_use_cases": ["research and code in the background"],
            "tools": [
                *({"name": name, "args": ["description"], "tables_read": [], "tables_changed": []}
                  for name in _ASYNC_JOB_TOOLS),
                *extra_tools,
            ],
            "tool_entrypoints": [
                *({"tool": name, "mode": "import", "module": "deepagents", "callable": name}
                  for name in _ASYNC_JOB_TOOLS),
                *extra_entries,
            ],
            "workers": [{"id": "researcher", "name": "researcher"}, {"id": "coder", "name": "coder"}],
        }
    )


def _async_source(tmp_path: Path) -> Path:
    source = tmp_path / "source"
    (source / "graphs" / "python" / "src").mkdir(parents=True)
    (source / "graphs" / "python" / "src" / "agent.py").write_text(
        "from deepagents import AsyncSubAgent\n", encoding="utf-8"
    )
    return source


def test_the_framework_s_own_worker_job_tools_need_no_world_code(tmp_path: Path) -> None:
    report = certify_tool_inventory(
        _async_deep_agents(), tmp_path, external_provider=False, source=_async_source(tmp_path)
    )

    assert {item.tool: item.availability for item in report.tools} == {
        name: ToolAvailability.RUNTIME_ONLY for name in _ASYNC_JOB_TOOLS
    }


def test_a_world_tool_whose_code_is_missing_is_still_rejected_beside_them(tmp_path: Path) -> None:
    source = _async_source(tmp_path)
    # The app's own tool, in its own module, with no compiled handler; and one from a library that writes a table.
    contract = _async_deep_agents(
        {"name": "save_report", "args": ["text"]},
        {"name": "store_row", "args": ["row"], "tables_changed": ["reports"]},
        extra_entries=(
            {"tool": "save_report", "mode": "import", "module": "src.agent", "callable": "save_report"},
            {"tool": "store_row", "mode": "import", "module": "somelib.sql", "callable": "store_row"},
        ),
    )
    (source / "graphs" / "python" / "src" / "__init__.py").write_text("", encoding="utf-8")

    report = certify_tool_inventory(contract, tmp_path, external_provider=False, source=source)

    by_tool = {item.tool: item.availability for item in report.tools}
    assert by_tool["save_report"] is ToolAvailability.REJECTED
    assert by_tool["store_row"] is ToolAvailability.REJECTED
    assert all(by_tool[name] is ToolAvailability.RUNTIME_ONLY for name in _ASYNC_JOB_TOOLS)


def test_job_tools_from_the_framework_s_own_library_in_its_monorepo_need_no_world_code(tmp_path: Path) -> None:
    """The deep agents repository as a live build met it: the `deepagents` library ships in the same repository as the
    async example that depends on it. Its job tools are still the framework's, not the app's world tools."""
    source = _async_source(tmp_path)
    library = source / "libs" / "deepagents"
    (library / "deepagents").mkdir(parents=True)
    (library / "deepagents" / "__init__.py").write_text("", encoding="utf-8")
    (library / "pyproject.toml").write_text("[project]\nname='deepagents'\nversion='1'\n", encoding="utf-8")
    (source / "graphs" / "python" / "pyproject.toml").write_text(
        "[project]\nname='async-subagents'\nversion='1'\ndependencies=['deepagents>=0.1', 'langgraph']\n",
        encoding="utf-8",
    )

    report = certify_tool_inventory(_async_deep_agents(), tmp_path, external_provider=False, source=source)

    assert {item.tool: item.availability for item in report.tools} == {
        name: ToolAvailability.RUNTIME_ONLY for name in _ASYNC_JOB_TOOLS
    }


def test_the_app_s_own_package_is_never_read_as_the_framework_s(tmp_path: Path) -> None:
    """A package the source holds as the app itself (no other project depends on it) keeps its tools world tools."""
    source = _async_source(tmp_path)
    app = source / "travel_concierge"
    (app / "deepagents").mkdir(parents=True)
    (app / "deepagents" / "__init__.py").write_text("", encoding="utf-8")
    (source / "pyproject.toml").write_text("[project]\nname='deepagents'\nversion='1'\n", encoding="utf-8")

    report = certify_tool_inventory(_async_deep_agents(), tmp_path, external_provider=False, source=source)

    assert all(item.availability is not ToolAvailability.RUNTIME_ONLY for item in report.tools)


def test_job_tools_a_framework_middleware_injects_are_the_framework_s_even_with_no_importable_seam(tmp_path: Path) -> None:
    """As the live deep agents build recorded them: `unreachable`, injected by deepagents.AsyncSubAgentMiddleware while
    the agent runs. Defined nowhere in the app's source, they are the framework's, not world tools to certify; the
    app's own tools beside them keep their checks."""
    source = _async_source(tmp_path)
    (source / "graphs" / "python" / "src" / "researcher.py").write_text(
        "def analyze_topic(topic):\n    return topic\n", encoding="utf-8"
    )
    contract = AgentContract.model_validate(
        {
            "agent": "supervisor",
            "real_use_cases": ["research and code in the background"],
            "tools": [
                *({"name": name, "args": ["description"]} for name in _ASYNC_JOB_TOOLS),
                {"name": "analyze_topic", "args": ["topic"]},
            ],
            "tool_entrypoints": [
                *(
                    {"tool": name, "mode": "unreachable", "callable": name,
                     "notes": "Injected dynamically by deepagents.AsyncSubAgentMiddleware"}
                    for name in _ASYNC_JOB_TOOLS
                ),
                {"tool": "analyze_topic", "mode": "unreachable", "callable": "analyze_topic"},
            ],
            "workers": [{"id": "researcher", "name": "researcher"}, {"id": "coder", "name": "coder"}],
        }
    )

    report = certify_tool_inventory(contract, tmp_path, external_provider=False, source=source)

    by_tool = {item.tool: item.availability for item in report.tools}
    assert all(by_tool[name] is ToolAvailability.RUNTIME_ONLY for name in _ASYNC_JOB_TOOLS)
    # No known framework injects this one: no seam is still a rejection, as before.
    assert by_tool["analyze_topic"] is ToolAvailability.REJECTED
    # Without workers it is no worker coordination: rejected, as before.
    alone = certify_tool_inventory(
        contract.model_copy(update={"workers": []}), tmp_path, external_provider=False, source=source
    )
    assert all(item.availability is ToolAvailability.REJECTED for item in alone.tools)


@pytest.mark.parametrize(
    ("tool", "notes", "uses_framework"),
    [
        # A factory-made customer tool (Tool(name="refund"), StructuredTool.from_function): same shape, no injector.
        ("refund", "built with StructuredTool.from_function", True),
        ("issue_refund", "registered through an MCP server", False),
        # A framework's tool name in an app that never uses that framework, with nothing saying it injects it.
        ("launch_async_subagent", "", False),
    ],
)
def test_a_tool_with_no_seam_that_no_known_framework_injects_stays_rejected(
    tmp_path: Path, tool: str, notes: str, uses_framework: bool
) -> None:
    source = tmp_path / "source"
    (source / "app").mkdir(parents=True)
    (source / "app" / "agent.py").write_text(
        ("from deepagents import AsyncSubAgent\n" if uses_framework else "")
        + "from langchain_core.tools import StructuredTool\n",
        encoding="utf-8",
    )
    contract = AgentContract.model_validate(
        {
            "agent": "returns",
            "real_use_cases": ["refunds"],
            "tools": [{"name": tool, "args": ["order_id"]}],
            "tool_entrypoints": [{"tool": tool, "mode": "unreachable", "notes": notes}],
            "workers": [{"id": "refund", "name": "refund"}],
        }
    )

    report = certify_tool_inventory(contract, tmp_path, external_provider=False, source=source)

    assert [item.availability for item in report.tools] == [ToolAvailability.REJECTED]


def test_the_build_check_lets_the_framework_s_injected_job_tools_through(tmp_path: Path) -> None:
    from fi.alk.harness.build import blockers

    source = _async_source(tmp_path)
    contract = AgentContract.model_validate(
        {
            "agent": "supervisor",
            "real_use_cases": ["research in the background"],
            "tools": [{"name": "launch_async_subagent", "args": ["description"]}],
            "tool_entrypoints": [{"tool": "launch_async_subagent", "mode": "unreachable"}],
            "workers": [{"id": "researcher", "name": "researcher"}],
        }
    )
    assert not [one for one in blockers(contract, str(source)) if "launch_async_subagent" in one]
    # A factory-made tool of the same shape still blocks the build.
    factory = contract.model_copy(
        update={
            "tools": [*contract.tools, *AgentContract.model_validate({"tools": [{"name": "refund"}]}).tools],
            "tool_entrypoints": [
                *contract.tool_entrypoints,
                *AgentContract.model_validate({"tool_entrypoints": [{"tool": "refund", "mode": "unreachable"}]}).tool_entrypoints,
            ],
        }
    )
    blocked = blockers(factory, str(source))
    assert [one for one in blocked if one.startswith("refund")]
    assert not [one for one in blocked if "launch_async_subagent" in one]


def _traced_contract(module="agent", callable="look_up_order"):
    return AgentContract.model_validate({
        "agent": "support", "real_use_cases": ["look up orders"],
        "tools": [{"name": "look_up_order"}],
        "tool_entrypoints": [{"tool": "look_up_order", "mode": "unreachable",
                              "module": module, "callable": callable}],
    })


def test_an_openai_agents_function_tool_recorded_unreachable_with_its_location_does_not_block_the_build(tmp_path):
    from fi.alk.harness.build import blockers

    (tmp_path / "agent.py").write_text("from agents import function_tool\n@function_tool\ndef look_up_order(order_id: str) -> str: ...\n")
    assert blockers(_traced_contract(), str(tmp_path)) == []


def test_certify_tool_inventory_keeps_a_traced_function_tool_runtime_only(tmp_path):
    from fi.alk.harness.tool_certification import ToolProbeMode

    (tmp_path / "agent.py").write_text("from agents import function_tool\n@function_tool\ndef look_up_order(order_id: str) -> str: ...\n")
    item, = certify_tool_inventory(_traced_contract(), tmp_path, external_provider=False, source=tmp_path).tools
    assert item.availability is ToolAvailability.RUNTIME_ONLY
    assert item.probe_mode is ToolProbeMode.RUNTIME_ONLY
    assert item.entrypoint_mode == "unreachable"
    assert item.schema_validated
    assert item.implementation_validated is False


@pytest.mark.parametrize("sdk_import", [True, False])
@pytest.mark.parametrize(("sdk_statement", "decorator"), [
    ("from agents import function_tool", "function_tool"),
    ("from agents import function_tool as sdk_tool", "sdk_tool()"),
    ("import agents", "agents.function_tool"),
    ("import agents as sdk", "sdk.function_tool()"),
])
def test_certification_of_factory_tools_agrees_with_the_build_gate(
    tmp_path, sdk_import, sdk_statement, decorator
):
    from fi.alk.harness.build import blockers
    from fi.alk.harness.tool_certification import ToolProbeMode

    (tmp_path / "agent.py").write_text(
        (sdk_statement + "\n" if sdk_import else "")
        + "class Desk:\n"
        "    def make_tool(self):\n"
        f"        @{decorator}\n"
        "        def look_up_order(order_id: str) -> str: ...\n"
        "        return look_up_order\n"
    )
    contract = _traced_contract()
    assert bool(blockers(contract, str(tmp_path))) is not sdk_import
    item, = certify_tool_inventory(
        contract, tmp_path, external_provider=False, source=tmp_path
    ).tools
    assert item.availability is (
        ToolAvailability.RUNTIME_ONLY if sdk_import else ToolAvailability.REJECTED
    )
    assert item.probe_mode is ToolProbeMode.RUNTIME_ONLY
    assert item.implementation_validated is False


@pytest.mark.parametrize("module,callable,code", [
    ("", "", "from agents import function_tool\ndef look_up_order(): ...\n"),
    ("agent", "look_up_order", "from agents import function_tool\n"),
    ("vendor.tools", "look_up_order", "from agents import function_tool\ndef look_up_order(): ...\n"),
    ("../agent", "look_up_order", "from agents import function_tool\ndef look_up_order(): ...\n"),
    ("agent", "bad-name", "from agents import function_tool\ndef look_up_order(): ...\n"),
])
def test_an_unreachable_tool_still_blocks_without_proof_it_is_traced(tmp_path, module, callable, code):
    from fi.alk.harness.build import blockers

    (tmp_path / "agent.py").write_text(code)
    contract = _traced_contract(module, callable)
    assert any("look_up_order" in problem for problem in blockers(contract, str(tmp_path)))
    item, = certify_tool_inventory(contract, tmp_path, external_provider=False, source=tmp_path).tools
    assert item.availability is ToolAvailability.REJECTED


def test_a_module_function_without_the_agents_sdk_blocks_the_build_but_is_watched_once_built(tmp_path):
    """build.blockers asks for proof the Agents SDK traces it; certification watches any module-level
    function the source defines (dev #497)."""
    from fi.alk.harness.build import blockers

    (tmp_path / "agent.py").write_text("def look_up_order(): ...\n")
    contract = _traced_contract()
    assert any("look_up_order" in problem for problem in blockers(contract, str(tmp_path)))
    item, = certify_tool_inventory(contract, tmp_path, external_provider=False, source=tmp_path).tools
    assert item.availability is ToolAvailability.RUNTIME_ONLY


def test_openai_agents_example_unreachable_tools_are_traced(tmp_path):
    import json
    import shutil
    from fi.alk.harness.build import blockers

    root = Path(__file__).resolve().parents[2]
    source = tmp_path / "source"
    shutil.copytree(root / "examples/harness/openai_agents_support", source)
    payload = json.loads((Path(__file__).parent / "fixtures/readings_12nov/openai_agents.json").read_text())
    for entry in payload["tool_entrypoints"]:
        entry["module"] = "agent"
    contract = AgentContract.model_validate(payload)
    assert blockers(contract, str(source)) == []
    report = certify_tool_inventory(contract, tmp_path, external_provider=False, source=source)
    assert report.total == 3
    assert all(item.availability is ToolAvailability.RUNTIME_ONLY for item in report.tools)


def _adk_travel_source(tmp_path: Path) -> Path:
    source = tmp_path / "source"
    insp = source / "travel_concierge" / "sub_agents" / "inspiration"
    book = source / "travel_concierge" / "sub_agents" / "booking"
    in_trip = source / "travel_concierge" / "sub_agents" / "in_trip"
    tools_dir = source / "travel_concierge" / "tools"
    for directory in (insp, book, in_trip, tools_dir):
        directory.mkdir(parents=True, exist_ok=True)
    (insp / "agent.py").write_text(
        "from google.adk.agents import Agent\n"
        "from google.adk.tools.agent_tool import AgentTool\n"
        "place_agent = Agent(name='place_agent', model='gemini-2.5-flash')\n"
        "poi_agent = Agent(name='poi_agent', model='gemini-2.5-flash')\n"
        "inspiration_agent = Agent(\n"
        "    name='inspiration_agent',\n"
        "    tools=[AgentTool(agent=place_agent), AgentTool(poi_agent)],\n"
        ")\n",
        encoding="utf-8",
    )
    (book / "agent.py").write_text(
        "from google.adk.agents import LlmAgent as Llm\n"
        "from google.adk.tools import AgentTool\n"
        "create_reservation = Llm(name='create_reservation', model='gemini-2.5-flash')\n"
        "booking_agent = Llm(name='booking_agent', tools=[AgentTool(agent=create_reservation)])\n",
        encoding="utf-8",
    )
    (in_trip / "agent.py").write_text(
        "from google.adk.agents import Agent\n"
        "from google.adk.tools.agent_tool import AgentTool\n"
        "def memorize(key, value): return {'status': 'ok'}\n"
        "day_of_agent = Agent(name='day_of_agent', model='gemini-2.5-flash')\n"
        "trip_monitor_agent = Agent(name='trip_monitor_agent', model='gemini-2.5-flash')\n"
        "in_trip_agent = Agent(\n"
        "    name='in_trip_agent',\n"
        "    sub_agents=[trip_monitor_agent],\n"
        "    tools=[AgentTool(agent=day_of_agent), memorize],\n"
        ")\n",
        encoding="utf-8",
    )
    (tools_dir / "search.py").write_text(
        "from google.adk.agents import Agent\n"
        "from google.adk.tools.agent_tool import AgentTool\n"
        "_search_agent = Agent(name='google_search_grounding', model='gemini-2.5-flash')\n"
        "google_search_grounding = AgentTool(agent=_search_agent)\n",
        encoding="utf-8",
    )
    return source


def test_adk_sub_agents_exposed_through_agent_tool_are_the_framework_s_coordination(
    tmp_path: Path,
) -> None:
    source = _adk_travel_source(tmp_path)
    contract = AgentContract.model_validate(
        {
            "agent": "travel_concierge",
            "real_use_cases": ["plan and book trips"],
            "tools": [
                {"name": "place_agent", "args": ["request"]},
                {"name": "poi_agent", "args": ["request"]},
                {"name": "create_reservation", "args": ["request"]},
                {"name": "google_search_grounding", "args": ["request"]},
            ],
            "tool_entrypoints": [
                {
                    "tool": "place_agent",
                    "mode": "unreachable",
                    "module": "travel_concierge.sub_agents.inspiration.agent",
                    "callable": "place_agent",
                },
                {
                    "tool": "poi_agent",
                    "mode": "unreachable",
                    "module": "travel_concierge.sub_agents.inspiration.agent",
                    "callable": "poi_agent",
                },
                {
                    "tool": "create_reservation",
                    "mode": "unreachable",
                    "module": "travel_concierge.sub_agents.booking.agent",
                    "callable": "create_reservation",
                },
                {
                    "tool": "google_search_grounding",
                    "mode": "unreachable",
                    "module": "travel_concierge.tools.search",
                    "callable": "google_search_grounding",
                },
            ],
            "workers": [
                {"id": "inspiration_agent", "name": "inspiration_agent"},
                {"id": "booking_agent", "name": "booking_agent"},
            ],
        }
    )

    report = certify_tool_inventory(contract, tmp_path, external_provider=False, source=source)

    assert len(report.tools) == 4
    for item in report.tools:
        assert item.availability is ToolAvailability.RUNTIME_ONLY
        assert item.probe_mode is ToolProbeMode.RUNTIME_ONLY
        assert item.implementation_validated is False
        assert "google.adk" in item.reason
        assert "sub-agent tool" in item.reason
        assert "workers" not in item.reason
    assert report.serves_external_driver is False


def test_adk_agent_tools_certify_without_entrypoints_or_workers(tmp_path: Path) -> None:
    source = _adk_travel_source(tmp_path)
    contract = AgentContract.model_validate(
        {
            "agent": "travel_concierge",
            "real_use_cases": ["plan and book trips"],
            "tools": [
                {"name": "place_agent", "args": ["request"]},
                {"name": "create_reservation", "args": ["request"]},
                {"name": "day_of_agent", "args": ["request"]},
                {"name": "google_search_grounding", "args": ["request"]},
                {"name": "trip_monitor_agent", "args": ["request"]},
            ],
            "tool_entrypoints": [],
            "workers": [],
        }
    )

    report = certify_tool_inventory(contract, tmp_path, external_provider=False, source=source)
    by_tool = {item.tool: item for item in report.tools}

    for name in ("place_agent", "create_reservation", "day_of_agent", "google_search_grounding"):
        item = by_tool[name]
        assert item.availability is ToolAvailability.RUNTIME_ONLY
        assert item.probe_mode is ToolProbeMode.RUNTIME_ONLY
        assert item.implementation_validated is False
        assert item.entrypoint_mode == "framework"
        assert "google.adk" in item.reason
        assert "sub-agent tool" in item.reason
        assert "workers" not in item.reason
    # Listed only in sub_agents=[...], never wrapped in AgentTool -> still rejected.
    assert by_tool["trip_monitor_agent"].availability is ToolAvailability.REJECTED
    assert by_tool["trip_monitor_agent"].entrypoint_mode == "missing"
    assert report.serves_external_driver is False


@pytest.mark.parametrize("with_entry", [True, False], ids=["with_entry", "no_entry"])
@pytest.mark.parametrize(
    ("code", "tool_name", "tables_read", "tables_changed"),
    [
        # name literal differs from tool name
        (
            "from google.adk.agents import Agent\nfrom google.adk.tools import AgentTool\n"
            "place_agent = Agent(name='other_agent')\nroot = Agent(name='root', tools=[AgentTool(agent=place_agent)])\n",
            "place_agent",
            [],
            [],
        ),
        # name= is a variable, not a string literal
        (
            "from google.adk.agents import Agent\nfrom google.adk.tools import AgentTool\n"
            "NAME = 'place_agent'\nplace_agent = Agent(name=NAME)\nroot = Agent(name='root', tools=[AgentTool(agent=place_agent)])\n",
            "place_agent",
            [],
            [],
        ),
        # only in sub_agents=[...], never wrapped in AgentTool
        (
            "from google.adk.agents import Agent\nfrom google.adk.tools import AgentTool\n"
            "place_agent = Agent(name='place_agent')\nroot = Agent(name='root', sub_agents=[place_agent])\n",
            "place_agent",
            [],
            [],
        ),
        # AgentTool wraps a different agent
        (
            "from google.adk.agents import Agent\nfrom google.adk.tools import AgentTool\n"
            "place_agent = Agent(name='place_agent')\nother = Agent(name='other')\n"
            "root = Agent(name='root', tools=[AgentTool(agent=other)])\n",
            "place_agent",
            [],
            [],
        ),
        # homegrown Agent class with no google.adk import
        (
            "class Agent:\n    def __init__(self, **kw): pass\nclass AgentTool:\n    def __init__(self, **kw): pass\n"
            "place_agent = Agent(name='place_agent')\nroot = Agent(name='root', tools=[AgentTool(agent=place_agent)])\n",
            "place_agent",
            [],
            [],
        ),
        # AgentTool(...) appears only in a string or comment
        (
            "from google.adk.agents import Agent\nfrom google.adk.tools import AgentTool\n"
            "place_agent = Agent(name='place_agent')\n# AgentTool(agent=place_agent)\n"
            "DOC = 'AgentTool(agent=place_agent)'\n",
            "place_agent",
            [],
            [],
        ),
        # defined inside a function, not at module top level
        (
            "from google.adk.agents import Agent\nfrom google.adk.tools import AgentTool\n"
            "def build():\n    place_agent = Agent(name='place_agent')\n    return AgentTool(agent=place_agent)\n",
            "place_agent",
            [],
            [],
        ),
        # BaseTool / FunctionTool instance is not accepted
        (
            "from google.adk.tools import FunctionTool, AgentTool\n"
            "def f(): pass\nplace_agent = FunctionTool(func=f)\n",
            "place_agent",
            [],
            [],
        ),
        # agent imported from another module
        (
            "from google.adk.agents import Agent\nfrom google.adk.tools import AgentTool\n"
            "from app.other import place_agent\nroot = Agent(name='root', tools=[AgentTool(agent=place_agent)])\n",
            "place_agent",
            [],
            [],
        ),
        # module does not parse
        (
            "from google.adk.agents import Agent\nplace_agent = Agent(name='place_agent'\n",
            "place_agent",
            [],
            [],
        ),
        # tool declares tables_changed
        (
            "from google.adk.agents import Agent\nfrom google.adk.tools import AgentTool\n"
            "place_agent = Agent(name='place_agent')\nroot = Agent(name='root', tools=[AgentTool(agent=place_agent)])\n",
            "place_agent",
            [],
            ["bookings"],
        ),
        # tool declares tables_read
        (
            "from google.adk.agents import Agent\nfrom google.adk.tools import AgentTool\n"
            "place_agent = Agent(name='place_agent')\nroot = Agent(name='root', tools=[AgentTool(agent=place_agent)])\n",
            "place_agent",
            ["bookings"],
            [],
        ),
        # a Python function with the same name exists in source (indented/nested or another file)
        (
            "from google.adk.agents import Agent\nfrom google.adk.tools import AgentTool\n"
            "class Helper:\n    def place_agent(self, x): return x\n"
            "sub = Agent(name='place_agent')\nroot = Agent(name='root', tools=[AgentTool(agent=sub)])\n",
            "place_agent",
            [],
            [],
        ),
        # top-level agent binding reassigned later
        (
            "from google.adk.agents import Agent\nfrom google.adk.tools import AgentTool\n"
            "place_agent = Agent(name='place_agent')\nplace_agent = object()\n"
            "root = Agent(name='root', tools=[AgentTool(agent=place_agent)])\n",
            "place_agent",
            [],
            [],
        ),
    ],
)
def test_adk_agent_tool_without_positive_evidence_stays_rejected(
    tmp_path: Path,
    with_entry: bool,
    code: str,
    tool_name: str,
    tables_read: list[str],
    tables_changed: list[str],
) -> None:
    source = tmp_path / "source"
    (source / "app").mkdir(parents=True)
    (source / "app" / "agent.py").write_text(code, encoding="utf-8")
    entries = (
        [{"tool": tool_name, "mode": "unreachable", "module": "app.agent", "callable": tool_name}]
        if with_entry
        else []
    )
    contract = AgentContract.model_validate(
        {
            "agent": "app",
            "real_use_cases": ["assist users"],
            "tools": [
                {
                    "name": tool_name,
                    "args": ["q"],
                    "tables_read": tables_read,
                    "tables_changed": tables_changed,
                }
            ],
            "tool_entrypoints": entries,
            "workers": [{"id": "w", "name": "w"}],
        }
    )

    report = certify_tool_inventory(contract, tmp_path, external_provider=False, source=source)

    assert [item.availability for item in report.tools] == [ToolAvailability.REJECTED]


def test_adk_agent_tool_rejects_duplicate_modules_non_agent_dirs_symlinks_and_ambiguous_entries(
    tmp_path: Path,
) -> None:
    adk_code = (
        "from google.adk.agents import Agent\nfrom google.adk.tools import AgentTool\n"
        "place_agent = Agent(name='place_agent')\nroot = Agent(name='root', tools=[AgentTool(agent=place_agent)])\n"
    )
    base_contract = AgentContract.model_validate(
        {
            "agent": "app",
            "real_use_cases": ["assist"],
            "tools": [{"name": "place_agent", "args": ["q"]}],
            "tool_entrypoints": [],
        }
    )

    # 1. Two modules expose the same ADK AgentTool name -> rejected.
    dup = tmp_path / "dup"
    (dup / "a").mkdir(parents=True)
    (dup / "b").mkdir(parents=True)
    (dup / "a" / "agent.py").write_text(adk_code, encoding="utf-8")
    (dup / "b" / "agent.py").write_text(adk_code, encoding="utf-8")
    assert certify_tool_inventory(base_contract, tmp_path, external_provider=False, source=dup).tools[0].availability is ToolAvailability.REJECTED

    # 2. Proof only under tests/ or a hidden dir -> rejected.
    for rel in ("tests/agent.py", ".hidden/agent.py"):
        hidden = tmp_path / rel.replace("/", "_")
        (hidden / Path(rel).parent).mkdir(parents=True)
        (hidden / rel).write_text(adk_code, encoding="utf-8")
        assert certify_tool_inventory(base_contract, tmp_path, external_provider=False, source=hidden).tools[0].availability is ToolAvailability.REJECTED

    # 3. Proof only via symlink pointing outside the source -> rejected.
    outside = tmp_path / "outside.py"
    outside.write_text(adk_code, encoding="utf-8")
    sym = tmp_path / "sym"
    (sym / "app").mkdir(parents=True)
    (sym / "app" / "agent.py").symlink_to(outside)
    assert certify_tool_inventory(base_contract, tmp_path, external_provider=False, source=sym).tools[0].availability is ToolAvailability.REJECTED

    # 4. Two entries plus valid proof -> stays ambiguous / rejected.
    good = _adk_travel_source(tmp_path / "good")
    ambiguous = AgentContract.model_validate(
        {
            "agent": "travel_concierge",
            "real_use_cases": ["plan"],
            "tools": [{"name": "place_agent", "args": ["q"]}],
            "tool_entrypoints": [
                {"tool": "place_agent", "mode": "unreachable", "module": "a", "callable": "place_agent"},
                {"tool": "place_agent", "mode": "unreachable", "module": "b", "callable": "place_agent"},
            ],
        }
    )
    row = certify_tool_inventory(ambiguous, tmp_path, external_provider=False, source=good).tools[0]
    assert (row.availability, row.entrypoint_mode) == (ToolAvailability.REJECTED, "ambiguous")

    # 5. source=None with no entry -> stays missing / rejected.
    row_no_src = certify_tool_inventory(base_contract, tmp_path, external_provider=False, source=None).tools[0]
    assert (row_no_src.availability, row_no_src.entrypoint_mode) == (ToolAvailability.REJECTED, "missing")


def test_adk_source_scan_runs_once_per_certification_and_build_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fi.alk.harness import tool_certification as mod
    from fi.alk.harness.build import blockers

    source = _adk_travel_source(tmp_path)
    contract = AgentContract.model_validate(
        {
            "agent": "travel_concierge",
            "real_use_cases": ["plan trips"],
            "tools": [
                {"name": "place_agent", "args": ["q"]},
                {"name": "poi_agent", "args": ["q"]},
                {"name": "create_reservation", "args": ["q"]},
                {"name": "google_search_grounding", "args": ["q"]},
            ],
            "tool_entrypoints": [],
        }
    )

    scan_calls = 0
    ships_calls = 0
    real_scan = mod.adk_agent_tool_names
    real_ships = mod._ships_google_adk

    def counting_scan(root: Path) -> frozenset[str]:
        nonlocal scan_calls
        scan_calls += 1
        return real_scan(root)

    def counting_ships(root: Path) -> bool:
        nonlocal ships_calls
        ships_calls += 1
        return real_ships(root)

    monkeypatch.setattr(mod, "adk_agent_tool_names", counting_scan)
    monkeypatch.setattr(mod, "_ships_google_adk", counting_ships)

    report = certify_tool_inventory(contract, tmp_path, external_provider=False, source=source)
    assert all(item.availability is ToolAvailability.RUNTIME_ONLY for item in report.tools)
    assert (scan_calls, ships_calls) == (1, 1)

    assert blockers(contract, str(source)) == []
    assert (scan_calls, ships_calls) == (2, 2)

    # Modifying the source between calls is observed immediately (no stale global cache).
    (source / "travel_concierge" / "tools" / "search.py").unlink()
    updated = certify_tool_inventory(contract, tmp_path, external_provider=False, source=source)
    by_tool = {item.tool: item for item in updated.tools}
    assert by_tool["google_search_grounding"].availability is ToolAvailability.REJECTED
    assert by_tool["place_agent"].availability is ToolAvailability.RUNTIME_ONLY
    assert (scan_calls, ships_calls) == (3, 3)


@pytest.mark.parametrize("with_entries", [True, False], ids=["with_entries", "no_entries_no_workers"])
def test_the_build_check_lets_adk_agent_tools_through(tmp_path: Path, with_entries: bool) -> None:
    from fi.alk.harness.build import blockers

    source = _adk_travel_source(tmp_path)
    entries = (
        [
            {
                "tool": "place_agent",
                "mode": "unreachable",
                "module": "travel_concierge.sub_agents.inspiration.agent",
                "callable": "place_agent",
            },
            {
                "tool": "google_search_grounding",
                "mode": "unreachable",
                "module": "travel_concierge.tools.search",
                "callable": "google_search_grounding",
            },
            {
                "tool": "invented_tool",
                "mode": "unreachable",
                "module": "travel_concierge.sub_agents.inspiration.agent",
                "callable": "invented_tool",
            },
        ]
        if with_entries
        else []
    )
    contract = AgentContract.model_validate(
        {
            "agent": "travel_concierge",
            "real_use_cases": ["plan trips"],
            "tools": [
                {"name": "place_agent", "args": ["request"]},
                {"name": "day_of_agent", "args": ["request"]},
                {"name": "google_search_grounding", "args": ["request"]},
                {"name": "invented_tool", "args": ["request"]},
            ],
            "tool_entrypoints": entries,
            "workers": [{"id": "inspiration_agent", "name": "inspiration_agent"}] if with_entries else [],
        }
    )
    blocked = blockers(contract, str(source))
    assert not [one for one in blocked if "place_agent" in one]
    assert not [one for one in blocked if "day_of_agent" in one]
    assert not [one for one in blocked if "google_search_grounding" in one]
    assert [one for one in blocked if one.startswith("invented_tool")]


@pytest.mark.parametrize("with_entry", [True, False], ids=["with_entry", "no_entry"])
@pytest.mark.parametrize("bundled_adk", ["google/adk/__init__.py", "google/adk.py"])
def test_adk_agent_tool_rejected_when_source_ships_google_adk(
    tmp_path: Path, bundled_adk: str, with_entry: bool
) -> None:
    source = _adk_travel_source(tmp_path)
    fake_adk = source / bundled_adk
    fake_adk.parent.mkdir(parents=True, exist_ok=True)
    fake_adk.write_text("# local fake google.adk\n", encoding="utf-8")
    entries = (
        [
            {
                "tool": "place_agent",
                "mode": "unreachable",
                "module": "travel_concierge.sub_agents.inspiration.agent",
                "callable": "place_agent",
            }
        ]
        if with_entry
        else []
    )
    contract = AgentContract.model_validate(
        {
            "agent": "travel_concierge",
            "real_use_cases": ["plan trips"],
            "tools": [{"name": "place_agent", "args": ["request"]}],
            "tool_entrypoints": entries,
            "workers": [{"id": "inspiration_agent", "name": "inspiration_agent"}],
        }
    )

    report = certify_tool_inventory(contract, tmp_path, external_provider=False, source=source)

    assert [item.availability for item in report.tools] == [ToolAvailability.REJECTED]


def _certification(
    tool: str,
    availability: ToolAvailability,
    probe_mode: ToolProbeMode,
) -> ToolCertification:
    return ToolCertification(
        tool=tool,
        entrypoint_mode="import",
        probe_mode=probe_mode,
        availability=availability,
        schema_validated=True,
        implementation_validated=True,
        reason="test",
    )


def test_external_driver_needs_a_handler_in_a_world_we_own() -> None:
    """Only a compiled handler running in our own world can serve a trainer.

    An external trainer never runs the submitted agent, so a tool executing inside that
    agent's process answers the call while the world is unchanged.
    """
    drivable = _certification(
        "refund", ToolAvailability.CERTIFIED, ToolProbeMode.DISPOSABLE_WORLD
    )
    assert ToolCertificationReport.create([drivable]).serves_external_driver

    for availability, probe_mode in [
        (ToolAvailability.RUNTIME_ONLY, ToolProbeMode.RUNTIME_ONLY),
        (ToolAvailability.REJECTED, ToolProbeMode.RUNTIME_ONLY),
        # Certified is not sufficient: effects must land in a world we own.
        (ToolAvailability.CERTIFIED, ToolProbeMode.RUNTIME_ONLY),
    ]:
        report = ToolCertificationReport.create(
            [_certification("refund", availability, probe_mode)]
        )
        assert not report.serves_external_driver
        assert [item.tool for item in report.external_driver_blockers] == ["refund"]


def test_one_agent_run_tool_blocks_the_bundle_and_is_named() -> None:
    report = ToolCertificationReport.create(
        [
            _certification("refund", ToolAvailability.CERTIFIED, ToolProbeMode.DISPOSABLE_WORLD),
            _certification("look_up", ToolAvailability.RUNTIME_ONLY, ToolProbeMode.RUNTIME_ONLY),
        ]
    )
    assert not report.serves_external_driver
    assert [item.tool for item in report.external_driver_blockers] == ["look_up"]


def test_a_bundle_with_no_tools_does_not_serve_a_trainer() -> None:
    """There is nothing for a trainer to drive, so an empty inventory is not a pass."""
    report = ToolCertificationReport.create([])
    assert not report.serves_external_driver
    assert report.external_driver_blockers == ()


# --- which tools a trainer can drive without the agent ------------------------------------------------------------


def _endpoint(name: str) -> RuntimeEndpoint:
    return RuntimeEndpoint(capability=name, protocol="http", address=f"http://127.0.0.1:1/{name}")


# What a trainer's door calls for a service tool: the lane's own tools service.
TOOLS = {"tools_api": _endpoint("tools_api")}


def _drivable(entries, tmp_path: Path, endpoints=None, *, handlers=(), **certify) -> dict[str, str | None]:
    (tmp_path / "handlers").mkdir(exist_ok=True)
    for name in handlers:
        (tmp_path / "handlers" / f"{name}.py").write_text("pass\n", encoding="utf-8")
    contract = AgentContract.model_validate(
        {
            "agent": "test",
            "real_use_cases": ["inspect status"],
            "tools": [{"name": entry["tool"], "args": ["id"]} for entry in entries],
            "tool_entrypoints": entries,
        }
    )
    report = certify_tool_inventory(contract, tmp_path, **{"external_provider": False, **certify})
    return drivable_tools(contract, report, endpoints or {})


def _import(tool: str, mode: str = "import") -> dict:
    return {"tool": tool, "mode": mode, "module": "agent", "callable": tool, "factory": "Agent()" if mode == "construct" else ""}


def _service(tool: str, endpoint: str = "/status") -> dict:
    return {"tool": tool, "mode": "service", "endpoint": endpoint, "method": "POST"}


def test_a_tool_with_a_sealed_handler_is_drivable_and_one_without_is_not(tmp_path: Path) -> None:
    verdicts = _drivable(
        [_import("sealed"), _import("built", "construct"), _import("unsealed")], tmp_path, handlers=["sealed", "built"]
    )
    assert verdicts["sealed"] is None and verdicts["built"] is None
    assert "handler is absent" in verdicts["unsealed"]


def test_a_service_tool_is_drivable_only_while_the_runtime_has_its_tools_service(tmp_path: Path) -> None:
    entries = [_service("check_status")]
    assert _drivable(entries, tmp_path, TOOLS) == {"check_status": None}
    assert "no tools service" in _drivable(entries, tmp_path, {})["check_status"]
    # The door calls `tools_api`, not the proxy in front of it: a proxy with no tools service is not a way in.
    proxy_only = {"tool_proxy": _endpoint("tool_proxy")}
    assert "no tools service" in _drivable(entries, tmp_path, proxy_only)["check_status"]


def test_a_service_entry_with_no_route_is_not_drivable(tmp_path: Path) -> None:
    """The door runs a service tool by its route; an entry naming only a service has none, whatever the lane serves."""
    entries = [{"tool": "find_user", "mode": "service", "service": "toolbox", "method": "POST"}]
    verdict = _drivable(entries, tmp_path, TOOLS)["find_user"]
    assert verdict is not None and "no route" in verdict


def test_a_route_with_a_path_parameter_is_not_driven(tmp_path: Path) -> None:
    verdicts = _drivable([_service("get_order", "/orders/{order_id}")], tmp_path, TOOLS)
    assert "path parameter" in verdicts["get_order"]


def test_a_tool_the_mcp_toolbox_serves_is_not_drivable_until_the_door_calls_a_toolbox(tmp_path: Path, monkeypatch) -> None:
    """A live proof plays a toolbox tool, but the door a trainer plays through (`chat_door`) has no MCP route: this is the
    one place that says so, for the server's offer and the audit alike."""
    listing = {"result": {"tools": [{"name": "find_user"}]}}
    monkeypatch.setattr(live_proof, "mcp_request", lambda *args, **kwargs: listing)
    entries = [{"tool": "find_user", "mode": "service", "service": "toolbox", "method": "POST"}, _service("other")]
    toolbox = {"mcp_toolbox": _endpoint("mcp_toolbox")}
    for endpoints in (toolbox, {**TOOLS, **toolbox}):
        verdict = _drivable(entries, tmp_path, endpoints)["find_user"]
        assert "MCP Toolbox" in verdict and "does not call a toolbox" in verdict
    assert _drivable(entries, tmp_path, {**TOOLS, **toolbox})["other"] is None, "its own route is still served"


def test_provider_tools_the_repo_backend_serves_are_drivable_and_connect_only_ones_are_not(tmp_path: Path) -> None:
    # Environment-backed and provider-import jobs hand certification `external_provider`: the provider calls the
    # route, the backend serves it. A connect-only job has no backend, so nothing is served.
    served = _drivable([_service("check_status")], tmp_path, TOOLS, external_provider=True)
    assert served == {"check_status": None}
    contract = AgentContract.model_validate(
        {"agent": "test", "real_use_cases": ["inspect status"], "tools": [{"name": "check_status"}], "tool_entrypoints": []}
    )
    connect_only = drivable_tools(contract, certify_tool_inventory(contract, tmp_path, external_provider=True), TOOLS)
    assert "owned by the connected provider agent" in connect_only["check_status"]
    unserved = _drivable([_import("check_status")], tmp_path, TOOLS, external_provider=True)
    assert "owned by the connected provider agent" in unserved["check_status"]


def test_a_provider_import_tool_with_an_http_seam_is_not_certified_as_the_providers(tmp_path: Path) -> None:
    contract = AgentContract.model_validate(
        {
            "agent": "test",
            "real_use_cases": ["inspect status"],
            "tools": [{"name": "check_status", "args": ["id"]}],
            "tool_entrypoints": [_service("check_status")],
        }
    )
    [row] = certify_tool_inventory(contract, tmp_path, external_provider=True).tools
    assert (row.entrypoint_mode, row.availability) == ("service", ToolAvailability.RUNTIME_ONLY)


def test_a_compose_native_tool_is_not_drivable(tmp_path: Path) -> None:
    verdicts = _drivable([_import("check_status")], tmp_path, TOOLS, handlers=["check_status"], native_observation=True)
    assert "execution is observed only in agent responses" in verdicts["check_status"]


def test_a_tool_the_certification_does_not_list_is_not_drivable(tmp_path: Path) -> None:
    contract = AgentContract.model_validate(
        {"agent": "test", "real_use_cases": ["x"], "tools": [{"name": "extra"}], "tool_entrypoints": []}
    )
    empty = ToolCertificationReport.create([])
    assert drivable_tools(contract, empty, {}) == {"extra": "the tool certification has no row for it"}


def test_fastmcp_method_registered_tools_certify_runtime_only_while_plain_helpers_reject(
    tmp_path: Path,
) -> None:
    from fi.alk.harness.build import blockers

    source = tmp_path / "source"
    pkg = source / "app" / "mcp_server"
    pkg.mkdir(parents=True)
    (source / "app" / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "base.py").write_text(
        "from fastmcp import FastMCP\n"
        "class BaseMCPServer:\n"
        "    def __init__(self, name='demo'):\n"
        "        self.mcp = FastMCP(name)\n",
        encoding="utf-8",
    )
    (pkg / "simple.py").write_text(
        "from fastmcp import FastMCP\n"
        "from app.mcp_server.base import BaseMCPServer\n"
        "def _unrelated():\n"
        "    server = FastMCP('other')\n"
        "    return server\n"
        "class SimpleMCPServer(BaseMCPServer):\n"
        "    def _register_tools(self):\n"
        "        @self.mcp.tool()\n"
        "        def add(a: int, b: int) -> int:\n"
        "            return a + b\n"
        "        @self.mcp.tool(name='sum_two')\n"
        "        def renamed_add(a: int, b: int) -> int:\n"
        "            return a + b\n"
        "        @agent.tool()\n"
        "        def unrelated_agent_tool(x: int) -> int:\n"
        "            return x\n"
        "        @agent.server.tool()\n"
        "        def leaked_binding_tool(x: int) -> int:\n"
        "            return x\n"
        "        def plain_helper(x: int) -> int:\n"
        "            return x\n"
        "class UnboundServer:\n"
        "    def _register_tools(self):\n"
        "        @self.mcp.tool()\n"
        "        def unbound_tool(x: int) -> int:\n"
        "            return x\n",
        encoding="utf-8",
    )

    contract = AgentContract.model_validate(
        {
            "agent": "fastmcp-demo",
            "real_use_cases": ["add numbers"],
            "tools": [
                {"name": "add", "args": ["a", "b"]},
                {"name": "sum_two", "args": ["a", "b"]},
                {"name": "renamed_add", "args": ["a", "b"]},
                {"name": "unrelated_agent_tool", "args": ["x"]},
                {"name": "leaked_binding_tool", "args": ["x"]},
                {"name": "unbound_tool", "args": ["x"]},
                {"name": "wrong_scope", "args": ["a", "b"]},
                {"name": "plain_helper", "args": ["x"]},
            ],
            "tool_entrypoints": [
                {
                    "tool": "add",
                    "mode": "unreachable",
                    "module": "app.mcp_server.simple",
                    "callable": "SimpleMCPServer._register_tools.add",
                },
                {
                    "tool": "sum_two",
                    "mode": "unreachable",
                    "module": "app.mcp_server.simple",
                    "callable": "SimpleMCPServer._register_tools.renamed_add",
                },
                {
                    "tool": "renamed_add",
                    "mode": "unreachable",
                    "module": "app.mcp_server.simple",
                    "callable": "SimpleMCPServer._register_tools.renamed_add",
                },
                {
                    "tool": "unrelated_agent_tool",
                    "mode": "unreachable",
                    "module": "app.mcp_server.simple",
                    "callable": "SimpleMCPServer._register_tools.unrelated_agent_tool",
                },
                {
                    "tool": "leaked_binding_tool",
                    "mode": "unreachable",
                    "module": "app.mcp_server.simple",
                    "callable": "SimpleMCPServer._register_tools.leaked_binding_tool",
                },
                {
                    "tool": "unbound_tool",
                    "mode": "unreachable",
                    "module": "app.mcp_server.simple",
                    "callable": "UnboundServer._register_tools.unbound_tool",
                },
                {
                    "tool": "wrong_scope",
                    "mode": "unreachable",
                    "module": "app.mcp_server.simple",
                    "callable": "SimpleMCPServer.other_method.add",
                },
                {
                    "tool": "plain_helper",
                    "mode": "unreachable",
                    "module": "app.mcp_server.simple",
                    "callable": "SimpleMCPServer._register_tools.plain_helper",
                },
            ],
        }
    )

    report = certify_tool_inventory(
        contract, tmp_path / "bundle", external_provider=False, source=source
    )
    by_tool = {row.tool: row for row in report.tools}
    assert by_tool["add"].availability is ToolAvailability.RUNTIME_ONLY
    assert by_tool["add"].implementation_validated is False
    assert "MCP server" in by_tool["add"].reason
    assert by_tool["sum_two"].availability is ToolAvailability.RUNTIME_ONLY
    assert by_tool["renamed_add"].availability is ToolAvailability.REJECTED
    assert by_tool["unrelated_agent_tool"].availability is ToolAvailability.REJECTED
    assert by_tool["leaked_binding_tool"].availability is ToolAvailability.REJECTED
    assert by_tool["unbound_tool"].availability is ToolAvailability.REJECTED
    assert by_tool["wrong_scope"].availability is ToolAvailability.REJECTED
    assert by_tool["plain_helper"].availability is ToolAvailability.REJECTED
    assert by_tool["plain_helper"].reason == "tool has no runnable implementation seam"

    # Parity with blockers(): registered MCP tools pass, invalid/unregistered ones fail.
    problems = blockers(contract, source_root=str(source))
    assert all(
        not p.startswith("add:") and not p.startswith("sum_two:") for p in problems
    )
    for bad in (
        "renamed_add",
        "unrelated_agent_tool",
        "leaked_binding_tool",
        "unbound_tool",
        "wrong_scope",
        "plain_helper",
    ):
        assert any(p.startswith(f"{bad}:") for p in problems)

    # Without fastmcp/mcp imports in the repo, @*.tool() nested functions stay rejected.
    non_mcp = tmp_path / "non_mcp"
    (non_mcp / "app").mkdir(parents=True)
    (non_mcp / "app" / "simple.py").write_text(
        "class Foo:\n"
        "    def reg(self):\n"
        "        @self.bar.tool()\n"
        "        def add(a: int, b: int) -> int:\n"
        "            return a + b\n",
        encoding="utf-8",
    )
    non_mcp_contract = AgentContract.model_validate(
        {
            "agent": "not-mcp",
            "real_use_cases": ["add"],
            "tools": [{"name": "add", "args": ["a", "b"]}],
            "tool_entrypoints": [
                {
                    "tool": "add",
                    "mode": "unreachable",
                    "module": "app.simple",
                    "callable": "add",
                }
            ],
        }
    )
    non_mcp_report = certify_tool_inventory(
        non_mcp_contract, tmp_path / "bundle2", external_provider=False, source=non_mcp
    )
    assert non_mcp_report.tools[0].availability is ToolAvailability.REJECTED

    # A function-local `from fastmcp import FastMCP` must not validate an out-of-scope call.
    scoped = tmp_path / "scoped_mcp"
    (scoped / "app").mkdir(parents=True)
    (scoped / "app" / "mod.py").write_text(
        "def unrelated():\n"
        "    from fastmcp import FastMCP\n"
        "    return FastMCP('x')\n"
        "class Server:\n"
        "    def reg(self):\n"
        "        mcp = FastMCP()\n"
        "        @mcp.tool()\n"
        "        def phantom():\n"
        "            return 1\n",
        encoding="utf-8",
    )
    scoped_contract = AgentContract.model_validate(
        {
            "agent": "scoped-mcp",
            "real_use_cases": ["phantom"],
            "tools": [{"name": "phantom", "args": []}],
            "tool_entrypoints": [
                {
                    "tool": "phantom",
                    "mode": "unreachable",
                    "module": "app.mod",
                    "callable": "Server.reg.phantom",
                }
            ],
        }
    )
    scoped_report = certify_tool_inventory(
        scoped_contract, tmp_path / "bundle3", external_provider=False, source=scoped
    )
    assert scoped_report.tools[0].availability is ToolAvailability.REJECTED

    # Bindings must not leak across same-named classes in different outer classes,
    # nor may class-body imports validate methods inside the class.
    cls_scoped = tmp_path / "cls_scoped_mcp"
    (cls_scoped / "app").mkdir(parents=True)
    (cls_scoped / "app" / "mod.py").write_text(
        "class OuterA:\n"
        "    from fastmcp import FastMCP\n"
        "    class Server:\n"
        "        def __init__(self):\n"
        "            from fastmcp import FastMCP\n"
        "            self.mcp = FastMCP('a')\n"
        "class OuterB:\n"
        "    class Server:\n"
        "        def reg(self):\n"
        "            @self.mcp.tool()\n"
        "            def leaked_cls():\n"
        "                return 1\n"
        "class ClassBodyImport:\n"
        "    from fastmcp import FastMCP\n"
        "    def __init__(self):\n"
        "        self.mcp = FastMCP('bad')\n"
        "    def reg(self):\n"
        "        @self.mcp.tool()\n"
        "        def bad_method_import():\n"
        "            return 1\n",
        encoding="utf-8",
    )
    cls_contract = AgentContract.model_validate(
        {
            "agent": "cls-scoped-mcp",
            "real_use_cases": ["check"],
            "tools": [
                {"name": "leaked_cls", "args": []},
                {"name": "bad_method_import", "args": []},
            ],
            "tool_entrypoints": [
                {
                    "tool": "leaked_cls",
                    "mode": "unreachable",
                    "module": "app.mod",
                    "callable": "OuterB.Server.reg.leaked_cls",
                },
                {
                    "tool": "bad_method_import",
                    "mode": "unreachable",
                    "module": "app.mod",
                    "callable": "ClassBodyImport.reg.bad_method_import",
                },
            ],
        }
    )
    cls_report = certify_tool_inventory(
        cls_contract, tmp_path / "bundle4", external_provider=False, source=cls_scoped
    )
    assert all(row.availability is ToolAvailability.REJECTED for row in cls_report.tools)


def test_fastmcp_registrar_method_callable_certifies_registered_tools_and_rejects_bogus(
    tmp_path: Path,
) -> None:
    """Reproduces live job 18d8ca93 (ZhouhaoJiang/fastapi-with-fatmcp-agent): world author emits
    callable='SimpleMCPServer._register_tools' (the enclosing registration method) for each nested
    @self.mcp.tool() tool. Registered tools certify RUNTIME_ONLY; unregistered or bogus names stay
    REJECTED."""
    from fi.alk.harness.build import blockers

    source = tmp_path / "source"
    pkg = source / "app" / "mcp_server"
    pkg.mkdir(parents=True)
    (source / "app" / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "base.py").write_text(
        "from fastmcp import FastMCP\n"
        "class BaseMCPServer:\n"
        "    def __init__(self, name='demo'):\n"
        "        self.mcp = FastMCP(name)\n",
        encoding="utf-8",
    )
    (pkg / "simple.py").write_text(
        "from app.mcp_server.base import BaseMCPServer\n"
        "class SimpleMCPServer(BaseMCPServer):\n"
        "    def _register_tools(self):\n"
        "        @self.mcp.tool()\n"
        "        def add(a: int, b: int) -> int:\n"
        "            return a + b\n"
        "        @self.mcp.tool()\n"
        "        def greet(name: str) -> str:\n"
        "            return name\n"
        "        @self.mcp.tool(name='custom_search')\n"
        "        def _search_impl(q: str) -> str:\n"
        "            return q\n"
        "        def plain_helper(x: int) -> int:\n"
        "            return x\n"
        "    def _other_method(self):\n"
        "        pass\n",
        encoding="utf-8",
    )

    contract = AgentContract.model_validate(
        {
            "agent": "fastmcp-registrar",
            "real_use_cases": ["add and greet"],
            "tools": [
                {"name": "add", "args": ["a", "b"]},
                {"name": "greet", "args": ["name"]},
                {"name": "custom_search", "args": ["q"]},
                {"name": "bogus_tool", "args": []},
                {"name": "plain_helper", "args": ["x"]},
                {"name": "wrong_method", "args": ["a", "b"]},
                {"name": "class_only", "args": ["a", "b"]},
            ],
            "tool_entrypoints": [
                {
                    "tool": "add",
                    "mode": "unreachable",
                    "module": "app.mcp_server.simple",
                    "callable": "SimpleMCPServer._register_tools",
                },
                {
                    "tool": "greet",
                    "mode": "unreachable",
                    "module": "app.mcp_server.simple",
                    "callable": "SimpleMCPServer._register_tools",
                },
                {
                    "tool": "custom_search",
                    "mode": "unreachable",
                    "module": "app.mcp_server.simple",
                    "callable": "SimpleMCPServer._register_tools",
                },
                {
                    "tool": "bogus_tool",
                    "mode": "unreachable",
                    "module": "app.mcp_server.simple",
                    "callable": "SimpleMCPServer._register_tools",
                },
                {
                    "tool": "plain_helper",
                    "mode": "unreachable",
                    "module": "app.mcp_server.simple",
                    "callable": "SimpleMCPServer._register_tools",
                },
                {
                    "tool": "wrong_method",
                    "mode": "unreachable",
                    "module": "app.mcp_server.simple",
                    "callable": "SimpleMCPServer._other_method",
                },
                {
                    "tool": "class_only",
                    "mode": "unreachable",
                    "module": "app.mcp_server.simple",
                    "callable": "SimpleMCPServer",
                },
            ],
        }
    )

    report = certify_tool_inventory(
        contract, tmp_path / "bundle", external_provider=False, source=source
    )
    by_tool = {row.tool: row for row in report.tools}
    for ok_tool in ("add", "greet", "custom_search"):
        assert by_tool[ok_tool].availability is ToolAvailability.RUNTIME_ONLY
        assert by_tool[ok_tool].implementation_validated is False
    for bad_tool in ("bogus_tool", "plain_helper", "wrong_method", "class_only"):
        assert by_tool[bad_tool].availability is ToolAvailability.REJECTED
        assert by_tool[bad_tool].reason == "tool has no runnable implementation seam"

    problems = blockers(contract, source_root=str(source))
    for ok_tool in ("add", "greet", "custom_search"):
        assert all(not p.startswith(f"{ok_tool}:") for p in problems)
    for bad_tool in ("bogus_tool", "plain_helper", "wrong_method", "class_only"):
        assert any(p.startswith(f"{bad_tool}:") for p in problems)
