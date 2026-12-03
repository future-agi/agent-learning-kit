"""An in-process tool with no callable seam, but a named function the source defines, is watched in the run.

The OpenAI Agents SDK wraps ``@function_tool`` functions in a tool object, so the reader records them as
``unreachable`` with their module and callable. The bundle watches such a callable while the agent runs (TH-8800);
certification must let it through as runtime-only instead of failing the build, and still reject a tool whose
function the source does not define.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from fi.alk.harness.contract import AgentContract
from fi.alk.harness.tool_certification import ToolAvailability, certify_tool_inventory

AGENT = '''from agents import function_tool


@function_tool
def get_order(order_id: str) -> str:
    return "{}"


@function_tool
async def issue_refund(order_id: str, amount: float) -> str:
    return "{}"
'''


def _contract(tool: str, *, module: str = "agent", callable_: str | None = None, mode: str = "unreachable"):
    return AgentContract.model_validate(
        {
            "agent": "returns",
            "real_use_cases": ["refunds"],
            "tools": [{"name": tool, "args": ["order_id"]}],
            "tool_entrypoints": [
                {
                    "tool": tool,
                    "mode": mode,
                    "module": module,
                    "callable": tool if callable_ is None else callable_,
                    "notes": "Decorated with openai-agents @function_tool",
                }
            ],
        }
    )


def _source(tmp_path: Path) -> Path:
    source = tmp_path / "source"
    source.mkdir()
    (source / "agent.py").write_text(AGENT, encoding="utf-8")
    return source


@pytest.mark.parametrize("tool", ["get_order", "issue_refund"])
def test_a_wrapped_in_process_tool_the_source_defines_is_runtime_only(tmp_path: Path, tool: str) -> None:
    report = certify_tool_inventory(_contract(tool), tmp_path, external_provider=False, source=_source(tmp_path))

    assert [item.availability for item in report.tools] == [ToolAvailability.RUNTIME_ONLY]
    assert report.tools[0].implementation_validated is False


@pytest.mark.parametrize(
    ("module", "callable_"),
    [
        ("agent", "list_refunds"),  # the source does not define it
        ("missing_module", "get_order"),  # no such file
        ("agent", ""),  # names no function
        ("", "get_order"),  # names no module
        ("..agent", "get_order"),  # not a module path
    ],
)
def test_a_tool_the_source_does_not_define_stays_rejected(tmp_path: Path, module: str, callable_: str) -> None:
    report = certify_tool_inventory(
        _contract("get_order", module=module, callable_=callable_),
        tmp_path,
        external_provider=False,
        source=_source(tmp_path),
    )

    assert [item.availability for item in report.tools] == [ToolAvailability.REJECTED]


def test_without_the_source_an_unreachable_tool_stays_rejected(tmp_path: Path) -> None:
    report = certify_tool_inventory(_contract("get_order"), tmp_path, external_provider=False)

    assert [item.availability for item in report.tools] == [ToolAvailability.REJECTED]
