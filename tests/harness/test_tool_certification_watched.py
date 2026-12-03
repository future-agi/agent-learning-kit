"""An in-process tool with no callable seam, but a module-level function the source defines, is watched in the run.

Some agent frameworks wrap a decorated function in their own tool object, so the reader records such a tool as
``unreachable`` with its module and callable. The bundle watches a module-level callable of that name while the
agent runs, so certification lets it through as runtime-only instead of failing the build. Anything the watcher
cannot bind by its bare name (a method, a nested function, a name that only appears in a docstring) or a function
the source does not define stays rejected.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from fi.alk.harness.contract import AgentContract
from fi.alk.harness.tool_certification import ToolAvailability, certify_tool_inventory

AGENT = '''from agents import function_tool


@function_tool
def lookup_item(item_id: str) -> str:
    return "{}"


@function_tool
async def update_item(item_id: str, quantity: int) -> str:
    return "{}"


class Helpers:
    def method_tool(self, item_id: str) -> str:
        return "{}"


def outer() -> None:
    def nested_tool(item_id: str) -> str:
        return "{}"


DOC = """
def docstring_tool(item_id):
    pass
"""
'''


def _contract(
    tool: str,
    *,
    module: str = "agent",
    callable_: str | None = None,
    mode: str = "unreachable",
):
    return AgentContract.model_validate(
        {
            "agent": "inventory",
            "real_use_cases": ["stock lookups"],
            "tools": [{"name": tool, "args": ["item_id"]}],
            "tool_entrypoints": [
                {
                    "tool": tool,
                    "mode": mode,
                    "module": module,
                    "callable": tool if callable_ is None else callable_,
                    "notes": "Decorated with a framework tool decorator",
                }
            ],
        }
    )


def _source(tmp_path: Path, relative: str = "agent.py") -> Path:
    source = tmp_path / "source"
    path = source / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(AGENT, encoding="utf-8")
    return source


def _availability(
    tmp_path: Path, contract: AgentContract, source: Path | None
) -> list[ToolAvailability]:
    report = certify_tool_inventory(
        contract, tmp_path, external_provider=False, source=source
    )
    return [item.availability for item in report.tools]


@pytest.mark.parametrize("tool", ["lookup_item", "update_item"])
def test_a_wrapped_in_process_tool_the_source_defines_is_runtime_only(
    tmp_path: Path, tool: str
) -> None:
    report = certify_tool_inventory(
        _contract(tool), tmp_path, external_provider=False, source=_source(tmp_path)
    )

    assert [item.availability for item in report.tools] == [
        ToolAvailability.RUNTIME_ONLY
    ]
    assert report.tools[0].implementation_validated is False


def test_a_module_under_a_src_layout_is_found(tmp_path: Path) -> None:
    source = _source(tmp_path, "src/app/agent.py")

    assert _availability(
        tmp_path, _contract("lookup_item", module="app.agent"), source
    ) == [ToolAvailability.RUNTIME_ONLY]


@pytest.mark.parametrize(
    ("module", "callable_"),
    [
        ("agent", "list_items"),  # the source does not define it
        ("agent", "method_tool"),  # a method: the watcher binds module-level names only
        ("agent", "nested_tool"),  # a nested function
        ("agent", "docstring_tool"),  # only inside a string
        ("missing_module", "lookup_item"),  # no such file
        ("agent", ""),  # names no function
        ("", "lookup_item"),  # names no module
        ("..agent", "lookup_item"),  # not a module path
    ],
)
def test_a_tool_the_source_does_not_define_at_module_level_stays_rejected(
    tmp_path: Path, module: str, callable_: str
) -> None:
    contract = _contract("lookup_item", module=module, callable_=callable_)

    assert _availability(tmp_path, contract, _source(tmp_path)) == [
        ToolAvailability.REJECTED
    ]


def test_without_the_source_an_unreachable_tool_stays_rejected(tmp_path: Path) -> None:
    assert _availability(tmp_path, _contract("lookup_item"), None) == [
        ToolAvailability.REJECTED
    ]
