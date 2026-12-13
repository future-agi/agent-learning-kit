"""Tests for static per-tool binding verdicts (`tool_binding.py`)."""

from __future__ import annotations

from pathlib import Path

from fi.alk.harness.bundle_author_v2 import DOOR_UNREACHED_SCRIPT
from fi.alk.harness.contract import AgentContract, Runtime, ToolEntry, ToolSpec
from fi.alk.harness.tool_binding import Binding, ToolBinding, document_part, tool_bindings


def _write(root: Path, relative: str, content: str) -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def test_js_factory_tools_are_factory_created(tmp_path: Path) -> None:
    source = tmp_path / "source"
    _write(
        source,
        "src/tools.ts",
        """import { defineTool } from "@futureagi/omega";

export function createTools(backend: unknown, state: unknown) {
  return [
    defineTool({
      name: "verify_requester",
      description: "Verify requester identity",
      handler: async () => ({ ok: true }),
    }),
    defineTool({
      name: "get_leave_balance",
      description: "Read leave balance",
      handler: async () => ({ days: 10 }),
    }),
  ];
}
""",
    )
    contract = AgentContract(
        agent="hr-payroll-desk",
        runtime=Runtime(language="node", command=["node", "dist/index.js"]),
        tools=[
            ToolSpec(name="verify_requester"),
            ToolSpec(name="get_leave_balance"),
        ],
        tool_entrypoints=[
            ToolEntry(
                tool="verify_requester",
                mode="unreachable",
                module="src/tools.ts",
                callable="createTools",
            ),
            ToolEntry(
                tool="get_leave_balance",
                mode="unreachable",
                module="src/tools.ts",
                callable="createTools",
            ),
        ],
    )

    verdicts = tool_bindings(contract, source)

    assert verdicts["verify_requester"] == ToolBinding(
        tool="verify_requester",
        code=Binding.FACTORY_CREATED,
        path="src/tools.ts",
        line=3,
    )
    assert verdicts["get_leave_balance"] == ToolBinding(
        tool="get_leave_balance",
        code=Binding.FACTORY_CREATED,
        path="src/tools.ts",
        line=3,
    )


def test_js_arrow_factory_tools_are_factory_created(tmp_path: Path) -> None:
    source = tmp_path / "source"
    _write(
        source,
        "src/tools.ts",
        """import { tool } from "ai";

export const buildTools = (ctx: { userId: string }) => ({
  verify_requester: tool({ description: "Verify" }),
});
""",
    )
    contract = AgentContract(
        runtime=Runtime(language="typescript", command=["node", "index.js"]),
        tools=[ToolSpec(name="verify_requester")],
        tool_entrypoints=[
            ToolEntry(
                tool="verify_requester",
                mode="unreachable",
                module="tools",
                callable="buildTools",
            )
        ],
    )

    verdicts = tool_bindings(contract, source)

    assert verdicts["verify_requester"] == ToolBinding(
        tool="verify_requester",
        code=Binding.FACTORY_CREATED,
        path="src/tools.ts",
        line=3,
    )


def test_js_module_level_tool_is_bound(tmp_path: Path) -> None:
    source = tmp_path / "source"
    _write(
        source,
        "src/tools.ts",
        """import { defineTool } from "@futureagi/omega";

export const verify_requester = defineTool({
  name: "verify_requester",
  description: "Verify requester",
});

export function get_leave_balance(employeeId: string) {
  return { employeeId, days: 12 };
}

export const lookupPayroll = defineTool({
  name: "lookup_payroll",
  description: "Lookup payroll",
});
""",
    )
    contract = AgentContract(
        runtime=Runtime(language="node", command=["node", "index.js"]),
        tools=[
            ToolSpec(name="verify_requester"),
            ToolSpec(name="get_leave_balance"),
            ToolSpec(name="lookup_payroll"),
        ],
        tool_entrypoints=[
            ToolEntry(
                tool="verify_requester",
                mode="unreachable",
                module="src/tools.ts",
                callable="verify_requester",
            ),
            ToolEntry(
                tool="get_leave_balance",
                mode="unreachable",
                module="src/tools.ts",
                callable="get_leave_balance",
            ),
            ToolEntry(
                tool="lookup_payroll",
                mode="unreachable",
                module="src/tools.ts",
                callable="lookupPayroll",
            ),
        ],
    )

    verdicts = tool_bindings(contract, source)

    assert verdicts["verify_requester"].code is Binding.BOUND
    assert verdicts["verify_requester"].path == "src/tools.ts"
    assert verdicts["verify_requester"].line == 3
    assert verdicts["get_leave_balance"].code is Binding.BOUND
    assert verdicts["get_leave_balance"].line == 8
    assert verdicts["lookup_payroll"].code is Binding.BOUND
    assert verdicts["lookup_payroll"].line == 12


def test_js_name_only_in_comment_or_other_function_is_not_inside_factory(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    _write(
        source,
        "src/tools.ts",
        """export function otherHelper() {
  return "mentioned_elsewhere";
}

export function createTools(ctx: unknown) {
  // comment_only_tool is only in a comment
  return [];
}
""",
    )
    contract = AgentContract(
        runtime=Runtime(language="node", command=["node", "index.js"]),
        tools=[
            ToolSpec(name="comment_only_tool"),
            ToolSpec(name="mentioned_elsewhere"),
        ],
        tool_entrypoints=[
            ToolEntry(
                tool="comment_only_tool",
                mode="unreachable",
                module="src/tools.ts",
                callable="createTools",
            ),
            ToolEntry(
                tool="mentioned_elsewhere",
                mode="unreachable",
                module="src/tools.ts",
                callable="createTools",
            ),
        ],
    )

    verdicts = tool_bindings(contract, source)

    assert verdicts["comment_only_tool"].code is not Binding.FACTORY_CREATED
    assert verdicts["comment_only_tool"].code is Binding.NOT_MODULE_LEVEL
    assert verdicts["mentioned_elsewhere"].code is not Binding.FACTORY_CREATED
    assert verdicts["mentioned_elsewhere"].code is Binding.BOUND


def test_python_closure_tool_is_factory_created(tmp_path: Path) -> None:
    source = tmp_path / "source"
    _write(
        source,
        "agent/tools.py",
        """def make_tools(db):
    def verify_requester(user_id: str) -> dict:
        return {"user_id": user_id}

    def get_leave_balance(user_id: str) -> dict:
        return {"days": 5}

    return [verify_requester, get_leave_balance]
""",
    )
    contract = AgentContract(
        runtime=Runtime(language="python", command=["python", "-m", "agent"]),
        tools=[
            ToolSpec(name="verify_requester"),
            ToolSpec(name="get_leave_balance"),
        ],
        tool_entrypoints=[
            ToolEntry(
                tool="verify_requester",
                mode="unreachable",
                module="agent.tools",
                callable="make_tools",
            ),
            ToolEntry(
                tool="get_leave_balance",
                mode="unreachable",
                module="agent.tools",
                callable="get_leave_balance",
            ),
        ],
    )

    verdicts = tool_bindings(contract, source)

    assert verdicts["verify_requester"] == ToolBinding(
        tool="verify_requester",
        code=Binding.FACTORY_CREATED,
        path="agent/tools.py",
        line=1,
    )
    assert verdicts["get_leave_balance"] == ToolBinding(
        tool="get_leave_balance",
        code=Binding.FACTORY_CREATED,
        path="agent/tools.py",
        line=1,
    )


def test_python_module_def_and_class_method_bound(tmp_path: Path) -> None:
    source = tmp_path / "source"
    _write(
        source,
        "agent/tools.py",
        """def lookup_order(order_id: str) -> dict:
    return {"order_id": order_id}


def watched_tool(query: str) -> str:
    return query


class OrderService:
    def cancel_order(self, order_id: str) -> dict:
        return {"cancelled": order_id}
""",
    )
    contract = AgentContract(
        runtime=Runtime(language="python", command=["python", "-m", "agent"]),
        tools=[
            ToolSpec(name="lookup_order"),
            ToolSpec(name="watched_tool"),
            ToolSpec(name="cancel_order"),
        ],
        tool_entrypoints=[
            ToolEntry(
                tool="lookup_order",
                mode="import",
                module="agent.tools",
                callable="lookup_order",
            ),
            ToolEntry(
                tool="watched_tool",
                mode="unreachable",
                module="agent.tools",
                callable="watched_tool",
            ),
            ToolEntry(
                tool="cancel_order",
                mode="import",
                module="agent.tools",
                callable="OrderService.cancel_order",
            ),
        ],
    )

    verdicts = tool_bindings(contract, source)

    assert verdicts["lookup_order"] == ToolBinding(
        tool="lookup_order",
        code=Binding.BOUND,
        path="agent/tools.py",
        line=1,
    )
    assert verdicts["watched_tool"] == ToolBinding(
        tool="watched_tool",
        code=Binding.BOUND,
        path="agent/tools.py",
        line=5,
    )
    assert verdicts["cancel_order"] == ToolBinding(
        tool="cancel_order",
        code=Binding.BOUND,
        path="agent/tools.py",
        line=10,
    )


def test_construct_entry_bound(tmp_path: Path) -> None:
    """LiveKit construct + factory shape stays bound (regression guard)."""
    source = tmp_path / "source"
    _write(
        source,
        "agent/intake.py",
        """class IntakeAgent:
    def __init__(self, state, client):
        self.state = state
        self.client = client

    async def lookup_lead(self, phone: str) -> dict:
        return {"phone": phone}
""",
    )
    contract = AgentContract(
        modality="voice",
        runtime=Runtime(language="python", command=["python", "-m", "agent.intake"]),
        tools=[ToolSpec(name="lookup_lead")],
        tool_entrypoints=[
            ToolEntry(
                tool="lookup_lead",
                mode="construct",
                module="agent.intake",
                callable="IntakeAgent.lookup_lead",
                factory="return IntakeAgent(state, client)",
            )
        ],
    )

    verdicts = tool_bindings(contract, source)

    assert verdicts["lookup_lead"] == ToolBinding(
        tool="lookup_lead",
        code=Binding.BOUND,
        path="agent/intake.py",
        line=6,
    )


def test_service_and_coordination_tools_bound(tmp_path: Path) -> None:
    source = tmp_path / "source"
    _write(
        source,
        "agent/main.py",
        """from google.adk.agents import Agent
from google.adk.tools.agent_tool import AgentTool

billing = Agent(name="billing_helper")
root = Agent(name="root", tools=[AgentTool(agent=billing)])
""",
    )
    contract = AgentContract(
        runtime=Runtime(language="python", command=["python", "-m", "agent.main"]),
        tools=[
            ToolSpec(name="charge_card"),
            ToolSpec(name="billing_helper"),
        ],
        tool_entrypoints=[
            ToolEntry(
                tool="charge_card",
                mode="service",
                service="payments",
                endpoint="/v1/charge",
                method="POST",
            )
        ],
    )

    verdicts = tool_bindings(contract, source)

    assert verdicts["charge_card"] == ToolBinding(
        tool="charge_card", code=Binding.BOUND
    )
    assert verdicts["billing_helper"] == ToolBinding(
        tool="billing_helper", code=Binding.BOUND
    )


def test_no_entrypoint_and_script_start(tmp_path: Path) -> None:
    source = tmp_path / "source"
    _write(source, "agent/tools.py", "def other():\n    return 1\n")
    contract = AgentContract(
        runtime=Runtime(language="python", command=["python", "agent/app.py"]),
        tools=[
            ToolSpec(name="missing_impl"),
            ToolSpec(name="script_tool"),
            ToolSpec(name="not_here"),
        ],
        tool_entrypoints=[
            ToolEntry(
                tool="script_tool",
                mode="import",
                module="agent.tools",
                callable="other",
                door_unreached=DOOR_UNREACHED_SCRIPT,
            ),
            ToolEntry(
                tool="not_here",
                mode="import",
                module="agent.tools",
                callable="missing_fn",
            ),
        ],
    )

    verdicts = tool_bindings(contract, source)

    assert verdicts["missing_impl"] == ToolBinding(
        tool="missing_impl", code=Binding.NO_ENTRYPOINT
    )
    assert verdicts["script_tool"] == ToolBinding(
        tool="script_tool", code=Binding.STARTED_AS_SCRIPT
    )
    assert verdicts["not_here"] == ToolBinding(
        tool="not_here", code=Binding.NOT_MODULE_LEVEL, path="agent/tools.py"
    )


def test_document_part_omits_none_path_and_line() -> None:
    part = document_part(
        {
            "verify_requester": ToolBinding(
                tool="verify_requester",
                code=Binding.FACTORY_CREATED,
                path="src/tools.ts",
                line=12,
            ),
            "charge_card": ToolBinding(
                tool="charge_card",
                code=Binding.BOUND,
            ),
        }
    )

    assert part == {
        "tools": [
            {
                "name": "verify_requester",
                "binding": "factory_created",
                "path": "src/tools.ts",
                "line": 12,
            },
            {
                "name": "charge_card",
                "binding": "bound",
            },
        ]
    }


def test_python_tracing_name_kwarg_stays_bound(tmp_path: Path) -> None:
    """B1: a non-tool call like tracer.start_as_current_span(name=...) must not flag factory_created."""
    source = tmp_path / "source"
    _write(
        source,
        "agent/tools.py",
        """def handle(x):
    with tracer.start_as_current_span(name="lookup_order"):
        return x


def make_structured_tools(db):
    return [StructuredTool.from_function(name="cancel_order", func=lambda oid: db.cancel(oid))]
""",
    )
    contract = AgentContract(
        runtime=Runtime(language="python", command=["python", "-m", "agent"]),
        tools=[
            ToolSpec(name="lookup_order"),
            ToolSpec(name="cancel_order"),
        ],
        tool_entrypoints=[
            ToolEntry(
                tool="lookup_order",
                mode="import",
                module="agent.tools",
                callable="handle",
            ),
            ToolEntry(
                tool="cancel_order",
                mode="unreachable",
                module="agent.tools",
                callable="make_structured_tools",
            ),
        ],
    )

    verdicts = tool_bindings(contract, source)

    assert verdicts["lookup_order"] == ToolBinding(
        tool="lookup_order",
        code=Binding.BOUND,
        path="agent/tools.py",
        line=1,
    )
    assert verdicts["cancel_order"] == ToolBinding(
        tool="cancel_order",
        code=Binding.FACTORY_CREATED,
        path="agent/tools.py",
        line=6,
    )


def test_python_star_import_getattr_match_and_trystar_stay_bound(
    tmp_path: Path,
) -> None:
    """B2: star re-exports, module __getattr__, match, and except* definitions must stay bound."""
    source = tmp_path / "source"
    _write(source, "agent/star/__init__.py", "from .impl import *\n")
    _write(source, "agent/star/impl.py", "def lookup_order(oid):\n    return oid\n")
    _write(
        source,
        "agent/dynamic.py",
        "def __getattr__(name):\n    return lambda *a, **k: name\n",
    )
    _write(
        source,
        "agent/matched.py",
        """MODE = "prod"
match MODE:
    case "prod":
        def lookup_matched(oid):
            return oid
""",
    )
    _write(
        source,
        "agent/trystar.py",
        """try:
    pass
except* ValueError:
    def lookup_trystar(oid):
        return oid
""",
    )
    contract = AgentContract(
        runtime=Runtime(language="python", command=["python", "-m", "agent"]),
        tools=[
            ToolSpec(name="lookup_order"),
            ToolSpec(name="lookup_dynamic"),
            ToolSpec(name="lookup_matched"),
            ToolSpec(name="lookup_trystar"),
        ],
        tool_entrypoints=[
            ToolEntry(
                tool="lookup_order",
                mode="import",
                module="agent.star",
                callable="lookup_order",
            ),
            ToolEntry(
                tool="lookup_dynamic",
                mode="import",
                module="agent.dynamic",
                callable="lookup_dynamic",
            ),
            ToolEntry(
                tool="lookup_matched",
                mode="import",
                module="agent.matched",
                callable="lookup_matched",
            ),
            ToolEntry(
                tool="lookup_trystar",
                mode="import",
                module="agent.trystar",
                callable="lookup_trystar",
            ),
        ],
    )

    verdicts = tool_bindings(contract, source)

    assert verdicts["lookup_order"].code is Binding.BOUND
    assert verdicts["lookup_dynamic"].code is Binding.BOUND
    assert verdicts["lookup_matched"].code is Binding.BOUND
    assert verdicts["lookup_trystar"].code is Binding.BOUND


def test_js_switch_case_dispatcher_stays_bound(tmp_path: Path) -> None:
    """B3: a JS dispatcher switching on tool name strings must not be flagged as factory_created."""
    source = tmp_path / "source"
    _write(
        source,
        "src/tools.ts",
        """export async function handleToolCall(name: string, args: Record<string, unknown>) {
  switch (name) {
    case 'lookup_order':
      return { ok: true, args };
    case "cancel_order":
      return { cancelled: true };
    default:
      throw new Error(`unknown ${name}`);
  }
}
""",
    )
    contract = AgentContract(
        runtime=Runtime(language="node", command=["node", "dist/index.js"]),
        tools=[
            ToolSpec(name="lookup_order"),
            ToolSpec(name="cancel_order"),
        ],
        tool_entrypoints=[
            ToolEntry(
                tool="lookup_order",
                mode="unreachable",
                module="src/tools.ts",
                callable="handleToolCall",
            ),
            ToolEntry(
                tool="cancel_order",
                mode="unreachable",
                module="src/tools.ts",
                callable="handleToolCall",
            ),
        ],
    )

    verdicts = tool_bindings(contract, source)

    assert verdicts["lookup_order"].code is Binding.BOUND
    assert verdicts["cancel_order"].code is Binding.BOUND
