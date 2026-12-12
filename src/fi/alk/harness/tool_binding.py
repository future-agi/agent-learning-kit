"""Static, closed binding verdict per declared tool.

One pure classifier feeds every consumer — the stored agent document (Definition flags),
chat-readiness failure messages, C1 v2 ``failure-cause.json``, and static tool certification
reasons — so the vocabulary and verdicts cannot drift across repos or stages.
"""

from __future__ import annotations

import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .contract import AgentContract, ToolEntry, runtime_owns_tools
from .source_tool_evidence import (
    defined_tool_names,
    python_module_parsed_path,
    python_tool_site,
    script_module_defines,
    script_module_path,
    script_tool_site,
)

if sys.version_info >= (3, 11):
    from enum import StrEnum as _StrEnum
else:  # pragma: no cover - Python 3.10 fallback
    from enum import Enum

    class _StrEnum(str, Enum):
        def __str__(self) -> str:
            return str(self.value)


class Binding(_StrEnum):
    """Closed vocabulary describing whether and why the world can bind a declared tool."""

    BOUND = "bound"
    FACTORY_CREATED = "factory_created"
    NOT_MODULE_LEVEL = "not_module_level"
    NO_ENTRYPOINT = "no_entrypoint"
    STARTED_AS_SCRIPT = "started_as_script"
    IMPORT_FAILED = "import_failed"
    CALL_FAILED = "call_failed"


@dataclass(frozen=True)
class ToolBinding:
    """Binding verdict for one tool, with optional portable source location of its declaration."""

    tool: str
    code: Binding
    path: str | None = None
    line: int | None = None


def _dir_in(root: Path, rel: str) -> Path | None:
    cleaned = rel.strip().strip("/")
    if not cleaned or "\\" in cleaned or ".." in Path(cleaned).parts:
        return None
    try:
        candidate = (root / cleaned).resolve()
    except OSError:
        return None
    if candidate.is_relative_to(root) and candidate.is_dir():
        return candidate
    return None


def _python_search_bases(contract: AgentContract, source: Path) -> list[Path]:
    root = source.resolve()
    bases: list[Path] = []
    seen: set[Path] = set()

    def _add(folder: Path) -> None:
        for candidate in (folder, folder / "src"):
            if candidate not in seen:
                seen.add(candidate)
                bases.append(candidate)

    runtime = contract.runtime
    if runtime is not None:
        for rel in (runtime.workdir, runtime.source_subfolder or ""):
            folder = _dir_in(root, rel)
            if folder is not None:
                _add(folder)
    _add(root)
    return bases


def _js_search_bases(contract: AgentContract, source: Path) -> list[Path]:
    from .tool_certification import _script_search_bases

    root = source.resolve()
    bases = list(_script_search_bases(contract, root))
    seen = set(bases)
    runtime = contract.runtime
    if runtime is not None and (runtime.source_subfolder or "").strip():
        folder = _dir_in(root, runtime.source_subfolder or "")
        if folder is not None:
            for candidate in (folder, folder / "src"):
                if candidate not in seen:
                    seen.add(candidate)
                    bases.insert(0, candidate)
    return bases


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

    return cleaned == DOOR_UNREACHED_SCRIPT or "started as a script" in cleaned.lower()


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
    # e.g. unusual syntax where body-span matching could not prove enclosure.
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

    parsed_path = python_module_parsed_path(source, bases, entry.module)
    if parsed_path is not None:
        # The module lives in the submitted source and parsed cleanly without binding the callable.
        return ToolBinding(
            tool=tool_name,
            code=Binding.NOT_MODULE_LEVEL,
            path=parsed_path.as_posix(),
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
    js_bases = _js_search_bases(contract, source) if (source is not None and is_js) else []
    py_bases = (
        _python_search_bases(contract, source) if (source is not None and not is_js) else []
    )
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
            verdicts[tool.name] = _classify_js_tool(tool.name, entry, source, js_bases)
        else:
            verdicts[tool.name] = _classify_python_tool(
                tool.name, entry, source, py_bases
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
