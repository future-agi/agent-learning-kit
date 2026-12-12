"""Static, closed binding verdict per declared tool.

One pure classifier feeds every consumer — the stored agent document (Definition flags),
chat-readiness failure messages, C1 v2 ``failure-cause.json``, and static tool certification
reasons — so the vocabulary and verdicts cannot drift across repos or stages.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from .contract import AgentContract, ToolEntry, runtime_owns_tools
from .failure_reasons import Binding, ToolBinding
from .source_tool_evidence import (
    contract_search_bases,
    defined_tool_names,
    python_module_binding_status,
    python_tool_site,
    script_module_defines,
    script_module_path,
    script_tool_site,
)


def _preferred_entry(matches: list[ToolEntry]) -> ToolEntry:
    for entry in matches:
        if entry.mode == "service":
            return entry
    return matches[0]


def _is_script_start_unreached(door_unreached: str) -> bool:
    cleaned = door_unreached.strip()
    if not cleaned:
        return False
    from .bundle_author_v2 import DOOR_UNREACHED_SCRIPT

    return cleaned == DOOR_UNREACHED_SCRIPT


def _classify_js_tool(
    tool_name: str,
    entry: ToolEntry,
    source: Path | None,
    bases: Sequence[Path],
) -> ToolBinding:
    if not entry.module.strip() or not entry.callable.strip():
        return ToolBinding(tool=tool_name, code=Binding.NO_ENTRYPOINT)
    if source is None:
        return ToolBinding(tool=tool_name, code=Binding.BOUND)
    site = script_tool_site(source, bases, entry.module, entry.callable, tool_name)
    if site is not None:
        kind, relpath, line = site
        code = Binding.FACTORY_CREATED if kind == "inside_callable" else Binding.BOUND
        return ToolBinding(tool=tool_name, code=code, path=relpath.as_posix(), line=line)
    # Fail safe toward bound when the callable is top-level and references the tool,
    # e.g. dispatcher switch statements or unusual syntax where factory construction isn't proven.
    if script_module_defines(source, bases, entry.module, entry.callable, tool_name):
        return ToolBinding(tool=tool_name, code=Binding.BOUND)
    mod_path = script_module_path(source, bases, entry.module)
    if mod_path is not None:
        return ToolBinding(
            tool=tool_name,
            code=Binding.NOT_MODULE_LEVEL,
            path=mod_path.as_posix(),
        )
    if entry.mode in {"import", "construct"}:
        return ToolBinding(tool=tool_name, code=Binding.BOUND)
    return ToolBinding(tool=tool_name, code=Binding.NOT_MODULE_LEVEL)


def _classify_python_tool(
    tool_name: str,
    entry: ToolEntry,
    source: Path | None,
    bases: Sequence[Path],
) -> ToolBinding:
    if not entry.module.strip() or not entry.callable.strip():
        return ToolBinding(tool=tool_name, code=Binding.NO_ENTRYPOINT)
    if source is None:
        if entry.mode in {"import", "construct"}:
            return ToolBinding(tool=tool_name, code=Binding.BOUND)
        return ToolBinding(tool=tool_name, code=Binding.NOT_MODULE_LEVEL)

    site = python_tool_site(source, bases, entry.module, entry.callable, tool_name)
    if site is not None:
        kind, relpath, line = site
        code = Binding.FACTORY_CREATED if kind == "inside_callable" else Binding.BOUND
        return ToolBinding(tool=tool_name, code=code, path=relpath.as_posix(), line=line)

    # For unreachable entries, also honor _watched_in_source on the root (parity with certification).
    if entry.mode in {"", "unreachable"}:
        from .tool_certification import _watched_in_source

        if _watched_in_source(entry, source):
            return ToolBinding(tool=tool_name, code=Binding.BOUND)

    status = python_module_binding_status(source, bases, entry.module)
    if status is not None:
        kind, relpath = status
        if kind == "dynamic":
            # Star re-exports or module-level __getattr__ resolve attributes at runtime; fail safe.
            return ToolBinding(tool=tool_name, code=Binding.BOUND)
        return ToolBinding(
            tool=tool_name,
            code=Binding.NOT_MODULE_LEVEL,
            path=relpath.as_posix(),
        )
    # Absent or unparseable module in source: installed libraries and unparseable files stay bound
    # for import/construct entries, while unreachable entries without source proof stay not_module_level.
    if entry.mode in {"import", "construct"}:
        return ToolBinding(tool=tool_name, code=Binding.BOUND)
    return ToolBinding(tool=tool_name, code=Binding.NOT_MODULE_LEVEL)


def tool_bindings(
    contract: AgentContract, source: Path | None
) -> dict[str, ToolBinding]:
    """Compute a deterministic static binding verdict for every declared tool in ``contract``."""
    from .tool_certification import (
        adk_agent_tool_lookup,
        framework_coordination,
        javascript_runtime,
    )

    entries: dict[str, list[ToolEntry]] = {}
    for entry in contract.tool_entrypoints:
        entries.setdefault(entry.tool, []).append(entry)

    is_js = javascript_runtime(contract)
    runtime_owned = runtime_owns_tools(contract)
    adk_tools = adk_agent_tool_lookup(source) if source is not None else None
    bases = contract_search_bases(contract, source) if source is not None else []
    defined_py: set[str] | None = None

    verdicts: dict[str, ToolBinding] = {}
    for tool in contract.tools:
        matches = entries.get(tool.name, [])
        if not matches:
            if source is not None and framework_coordination(
                tool, None, contract, source, adk_tools=adk_tools
            ):
                verdicts[tool.name] = ToolBinding(tool=tool.name, code=Binding.BOUND)
                continue
            if runtime_owned:
                if source is None:
                    verdicts[tool.name] = ToolBinding(tool=tool.name, code=Binding.BOUND)
                    continue
                if not is_js:
                    if defined_py is None:
                        defined_py = defined_tool_names(source)
                    if tool.name in defined_py:
                        verdicts[tool.name] = ToolBinding(
                            tool=tool.name, code=Binding.BOUND
                        )
                        continue
            verdicts[tool.name] = ToolBinding(
                tool=tool.name, code=Binding.NO_ENTRYPOINT
            )
            continue

        entry = _preferred_entry(matches)
        if _is_script_start_unreached(entry.door_unreached):
            verdicts[tool.name] = ToolBinding(
                tool=tool.name, code=Binding.STARTED_AS_SCRIPT
            )
            continue
        if entry.mode == "service":
            if entry.endpoint.strip() or entry.service.strip():
                verdicts[tool.name] = ToolBinding(tool=tool.name, code=Binding.BOUND)
            else:
                verdicts[tool.name] = ToolBinding(
                    tool=tool.name, code=Binding.NO_ENTRYPOINT
                )
            continue
        if source is not None and framework_coordination(
            tool, entry, contract, source, adk_tools=adk_tools
        ):
            verdicts[tool.name] = ToolBinding(tool=tool.name, code=Binding.BOUND)
            continue

        if is_js:
            verdicts[tool.name] = _classify_js_tool(tool.name, entry, source, bases)
        else:
            verdicts[tool.name] = _classify_python_tool(
                tool.name, entry, source, bases
            )

    return verdicts


def _binding_entry(item: ToolBinding) -> dict[str, Any]:
    out: dict[str, Any] = {
        "name": item.tool,
        "binding": item.code.value,
    }
    if item.path is not None:
        out["path"] = item.path
    if item.line is not None:
        out["line"] = item.line
    return out


def document_part(
    bindings: Mapping[str, ToolBinding] | Sequence[ToolBinding],
) -> dict[str, Any]:
    """Serialize bindings into the ``extension.tool_binding`` agent-document shape."""
    items = bindings.values() if isinstance(bindings, Mapping) else bindings
    return {"tools": [_binding_entry(item) for item in items]}


__all__ = [
    "Binding",
    "ToolBinding",
    "document_part",
    "tool_bindings",
]
