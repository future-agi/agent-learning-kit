"""Deterministic certification of the submitted agent tool inventory.

This layer never invents or executes agent behaviour.  It proves that every tool in the
contract has one unambiguous implementation seam in the authored bundle, and records when
behaviour can only be observed safely during a real call.
"""

from __future__ import annotations

import ast
import functools
import hashlib
import json
import os
import re
from collections.abc import Callable, Mapping
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .contract import AgentContract, runtime_owns_tools
from .runtime_selection import charged_path
from .source_tool_evidence import (
    adk_agent_tool_names,
    contract_search_bases,
    module_defines_top_level_function,
    script_module_defines,
)
from .world_door import READ_METHODS

if TYPE_CHECKING:
    from .failure_reasons import ToolBinding
    from .process_runtime import RuntimeEndpoint

TOOL_CERTIFICATION_SCHEMA_VERSION = "futureagi.tool-certification.v1"


class ToolProbeMode(str, Enum):
    READ_ONLY = "read_only"
    DISPOSABLE_WORLD = "disposable_world"
    PROVIDER_SANDBOX = "provider_sandbox"
    RUNTIME_ONLY = "runtime_only"


class ToolAvailability(str, Enum):
    CERTIFIED = "certified"
    RUNTIME_ONLY = "runtime_only"
    REJECTED = "rejected"


class ToolCertification(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    tool: str
    entrypoint_mode: str
    probe_mode: ToolProbeMode
    availability: ToolAvailability
    schema_validated: bool
    implementation_validated: bool
    reason: str


class ToolCertificationReport(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: str = TOOL_CERTIFICATION_SCHEMA_VERSION
    tools: tuple[ToolCertification, ...]
    certified_or_runtime_only: int = Field(ge=0)
    total: int = Field(ge=0)
    fingerprint: str

    @classmethod
    def create(cls, tools: list[ToolCertification]) -> "ToolCertificationReport":
        ordered = tuple(sorted(tools, key=lambda item: item.tool))
        raw: dict[str, Any] = {
            "schema_version": TOOL_CERTIFICATION_SCHEMA_VERSION,
            "tools": ordered,
            "certified_or_runtime_only": sum(
                item.availability is not ToolAvailability.REJECTED for item in ordered
            ),
            "total": len(ordered),
        }
        raw["fingerprint"] = _fingerprint(raw)
        return cls.model_validate(raw)

    @property
    def external_driver_blockers(self) -> tuple[ToolCertification, ...]:
        """Tools that stop this bundle serving a driver outside the submitted agent's process.

        An external RL trainer never runs the submitted agent, so a tool is only usable when
        this layer can execute it: ``CERTIFIED`` with ``DISPOSABLE_WORLD``, meaning a compiled
        handler exists in the bundle and its effects land in a world we own.

        ``RUNTIME_ONLY`` is the blocker that matters. Those tools are declared but execute
        inside the agent's own process or service, so a trainer calling one is acknowledged
        while nothing in the world changes -- see ``ProvisionedWorld.call``, which answers
        ``ok=True`` with ``execution="submitted_agent_runtime"``. Reward earned that way is
        measuring a tool that did nothing. ``REJECTED`` blocks for the plainer reason that no
        seam was found at all.
        """
        return tuple(
            item
            for item in self.tools
            if item.availability is not ToolAvailability.CERTIFIED
            or item.probe_mode is not ToolProbeMode.DISPOSABLE_WORLD
        )

    @property
    def serves_external_driver(self) -> bool:
        """Whether every declared tool can be driven without the submitted agent running.

        A bundle with no tools is not serviceable: there is nothing for a trainer to do.
        """
        return bool(self.tools) and not self.external_driver_blockers

    @model_validator(mode="after")
    def _canonical(self) -> "ToolCertificationReport":
        if self.schema_version != TOOL_CERTIFICATION_SCHEMA_VERSION:
            raise ValueError("tool_certification_schema_version_unsupported")
        if self.tools != tuple(sorted(self.tools, key=lambda item: item.tool)):
            raise ValueError("tool_certification_not_canonical")
        expected = _fingerprint(self.model_dump(mode="python", exclude={"fingerprint"}))
        if self.fingerprint != expected:
            raise ValueError("tool_certification_fingerprint_mismatch")
        return self


def _fingerprint(raw: dict[str, Any]) -> str:
    def jsonable(value: Any) -> Any:
        if isinstance(value, BaseModel):
            return value.model_dump(mode="json")
        if isinstance(value, Enum):
            return value.value
        if isinstance(value, tuple):
            return [jsonable(item) for item in value]
        if isinstance(value, dict):
            return {str(key): jsonable(value[key]) for key in sorted(value)}
        return value

    encoded = json.dumps(
        jsonable(raw), sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def _ships_google_adk(source: Path) -> bool:
    return any(
        (folder / "adk").exists() or (folder / "adk.py").is_file()
        for folder in _source_modules(source, "google")
        if folder.is_dir()
    )


def adk_agent_tool_lookup(source: Path) -> Callable[[], frozenset[str]]:
    """Per-call cached lookup of ADK ``AgentTool`` sub-agent names exposed by ``source``.

    Returns an empty set when ``source`` ships ``google.adk`` itself. Scanning is deferred until
    first called and lives only for the caller's pass so later source edits are never masked.
    """

    @functools.cache
    def lookup() -> frozenset[str]:
        if _ships_google_adk(source):
            return frozenset()
        return adk_agent_tool_names(source)

    return lookup


def framework_coordination(
    tool: Any,
    entry: Any | None,
    contract: AgentContract,
    source: Path,
    *,
    adk_tools: Callable[[], frozenset[str]] | None = None,
) -> str | None:
    """The framework name when a tool is provided by the agent framework (reading and changing no
    world table), else None: in a contract with workers, injected by a framework middleware or
    imported from a package the submitted source does not contain; or (with or without workers)
    an ADK sub-agent uniquely exposed in the source via ``google.adk`` ``AgentTool``."""
    if tool.tables_read or tool.tables_changed:
        return None
    if entry is not None and contract.workers:
        if entry.mode in {"", "unreachable"}:
            # Only on positive evidence: a known framework injects this tool.
            from .framework_servers import framework_injected

            injected = framework_injected(
                tool.name, entry.notes, lambda package: _source_imports(source, package)
            )
            if injected:
                return injected
        elif entry.mode in {"import", "construct"}:
            package = entry.module.strip().split(".")[0]
            if not package:
                return None
            found = _source_modules(source, package)
            # Absent from the source, or shipped there only as the framework's own library that the app depends on (a
            # framework's monorepo holds both the library and its example apps).
            if not found or _library_the_app_depends_on(source, package, found):
                return package
            return None
        else:
            return None
    if entry is None or entry.mode in {"", "unreachable"}:
        names = adk_tools() if adk_tools is not None else adk_agent_tool_lookup(source)()
        if tool.name in names:
            return "google.adk"
    return None


def traced_framework_tool(entry: Any, source: Path) -> bool:
    """Whether the source supplies an Agents SDK tool observed in its own process."""
    return bool(traced_framework_tool_bindings(entry, source))


def traced_framework_tool_bindings(entry: Any, source: Path) -> list[dict[str, str]]:
    """Source functions the local observer can watch without enabling SDK tracing.

    Discovery may name a module relative to the selected package. Resolve its actual
    package name from the submitted files, without importing the customer's code.
    """
    from .python_source import parsed, read_module

    if entry.mode != "unreachable" or not entry.module or not entry.callable:
        return []
    parts = entry.module.split(".")
    name = entry.callable.rsplit(".", 1)[-1]
    if not all(part.isidentifier() for part in parts) or not name.isidentifier():
        return []
    if not _source_imports(source, "agents"):
        return []
    module = "/".join(parts)
    matches = []
    for path in (*source.rglob(f"{module}.py"), *source.rglob(f"{module}/__init__.py")):
        if any(
            part.startswith(".") or part in {"site-packages", "node_modules"}
            for part in path.relative_to(source).parts
        ):
            continue
        tree = parsed(read_module(path) or "")
        if tree is None:
            continue
        decorators = {"function_tool"}
        sdk_modules = {"agents"}
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module == "agents":
                decorators.update(
                    alias.asname or alias.name
                    for alias in node.names
                    if alias.name == "function_tool"
                )
            elif isinstance(node, ast.Import):
                sdk_modules.update(
                    alias.asname or alias.name
                    for alias in node.names
                    if alias.name == "agents"
                )

        def sdk_decorator(node: ast.expr) -> bool:
            target = node.func if isinstance(node, ast.Call) else node
            return (
                isinstance(target, ast.Name) and target.id in decorators
            ) or (
                isinstance(target, ast.Attribute)
                and target.attr == "function_tool"
                and isinstance(target.value, ast.Name)
                and target.value.id in sdk_modules
            )

        # Nested helpers are not SDK tools merely because their module imports agents.
        # Parse real definitions, excluding function-shaped text inside strings/comments.
        if any(
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == name
            and (node in tree.body or any(sdk_decorator(d) for d in node.decorator_list))
            for node in ast.walk(tree)
        ):
            parts = [] if path.name == "__init__.py" else [path.stem]
            parent = path.parent
            while (parent / "__init__.py").is_file() and parent.is_relative_to(source):
                parts.insert(0, parent.name)
                parent = parent.parent
            resolved = ".".join(parts)
            matches.append({"name": entry.tool, "module": resolved, "callable": entry.callable})
    # An ambiguous basename cannot identify which implementation the agent invokes.
    return matches if len(matches) == 1 else []


def _record_fastmcp_import(
    node: ast.AST, ctors: set[str], mod_aliases: set[str]
) -> None:
    if isinstance(node, ast.ImportFrom) and node.module in {
        "fastmcp",
        "mcp.server.fastmcp",
    }:
        for alias in node.names:
            if alias.name == "FastMCP":
                ctors.add(alias.asname or alias.name)
    elif isinstance(node, ast.Import):
        for alias in node.names:
            if alias.name in {"fastmcp", "mcp.server.fastmcp"}:
                mod_aliases.add(alias.asname or alias.name)


def _is_mcp_server_constructor(
    value: ast.expr, ctors: set[str], mod_aliases: set[str]
) -> bool:
    if not isinstance(value, ast.Call):
        return False
    callee = value.func
    if isinstance(callee, ast.Name):
        return callee.id in ctors
    if isinstance(callee, ast.Attribute) and callee.attr == "FastMCP":
        dotted = _dotted_expr_name(callee.value)
        return dotted is not None and dotted in mod_aliases
    return False


def _dotted_expr_name(node: ast.expr) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        parent = _dotted_expr_name(node.value)
        return f"{parent}.{node.attr}" if parent else None
    return None


def _collect_mcp_server_bindings(
    tree: ast.Module,
) -> tuple[
    set[str],
    set[tuple[tuple[str, ...], str]],
    dict[tuple[str, ...], set[str]],
]:
    """Collect lexically scoped ``FastMCP(...)`` bindings: module globals, ``self.<attr>`` keyed
    by full enclosing class scope, and local variables per enclosing function scope. Follows
    Python LEGB scoping (class-body imports do not leak into methods)."""
    module_bindings: set[str] = set()
    class_self_bindings: set[tuple[tuple[str, ...], str]] = set()
    local_bindings: dict[tuple[str, ...], set[str]] = {}

    def _visit(
        node: ast.AST,
        scope: tuple[str, ...],
        enclosing_class_scope: tuple[str, ...] | None,
        ctors: set[str],
        mod_aliases: set[str],
        *,
        in_class_body: bool = False,
        outer_ctors: set[str] | None = None,
        outer_mod_aliases: set[str] | None = None,
    ) -> None:
        children = list(ast.iter_child_nodes(node))
        for child in children:
            if isinstance(child, (ast.Import, ast.ImportFrom)):
                _record_fastmcp_import(child, ctors, mod_aliases)
        for child in children:
            if isinstance(child, (ast.Import, ast.ImportFrom)):
                continue
            if isinstance(child, ast.ClassDef):
                # Python class scopes are not enclosing scopes for methods or nested classes.
                base_ctors = set(outer_ctors if in_class_body and outer_ctors is not None else ctors)
                base_mods = set(
                    outer_mod_aliases
                    if in_class_body and outer_mod_aliases is not None
                    else mod_aliases
                )
                cls_scope = (*scope, child.name)
                _visit(
                    child,
                    cls_scope,
                    cls_scope,
                    set(base_ctors),
                    set(base_mods),
                    in_class_body=True,
                    outer_ctors=base_ctors,
                    outer_mod_aliases=base_mods,
                )
            elif isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                fn_ctors = set(outer_ctors if in_class_body and outer_ctors is not None else ctors)
                fn_mods = set(
                    outer_mod_aliases
                    if in_class_body and outer_mod_aliases is not None
                    else mod_aliases
                )
                _visit(
                    child,
                    (*scope, child.name),
                    enclosing_class_scope,
                    fn_ctors,
                    fn_mods,
                    in_class_body=False,
                )
            elif isinstance(child, ast.Assign) and _is_mcp_server_constructor(
                child.value, ctors, mod_aliases
            ):
                for target in child.targets:
                    if isinstance(target, ast.Name):
                        if not scope:
                            module_bindings.add(target.id)
                        elif not in_class_body:
                            local_bindings.setdefault(scope, set()).add(target.id)
                    elif (
                        isinstance(target, ast.Attribute)
                        and isinstance(target.value, ast.Name)
                        and target.value.id in {"self", "cls"}
                        and enclosing_class_scope is not None
                    ):
                        class_self_bindings.add((enclosing_class_scope, target.attr))
            elif (
                isinstance(child, ast.AnnAssign)
                and child.value is not None
                and _is_mcp_server_constructor(child.value, ctors, mod_aliases)
            ):
                target = child.target
                if isinstance(target, ast.Name):
                    if not scope:
                        module_bindings.add(target.id)
                    elif not in_class_body:
                        local_bindings.setdefault(scope, set()).add(target.id)
                elif (
                    isinstance(target, ast.Attribute)
                    and isinstance(target.value, ast.Name)
                    and target.value.id in {"self", "cls"}
                    and enclosing_class_scope is not None
                ):
                    class_self_bindings.add((enclosing_class_scope, target.attr))
            else:
                _visit(
                    child,
                    scope,
                    enclosing_class_scope,
                    ctors,
                    mod_aliases,
                    in_class_body=in_class_body,
                    outer_ctors=outer_ctors,
                    outer_mod_aliases=outer_mod_aliases,
                )

    _visit(tree, (), None, set(), set())
    return module_bindings, class_self_bindings, local_bindings


def _find_class_at_scope(
    tree: ast.Module, target_scope: tuple[str, ...]
) -> ast.ClassDef | None:
    def _walk(node: ast.AST, scope: tuple[str, ...]) -> ast.ClassDef | None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.ClassDef):
                child_scope = (*scope, child.name)
                if child_scope == target_scope:
                    return child
                found = _walk(child, child_scope)
                if found is not None:
                    return found
            elif isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                found = _walk(child, (*scope, child.name))
                if found is not None:
                    return found
            else:
                found = _walk(child, scope)
                if found is not None:
                    return found
        return None

    return _walk(tree, ())


def _unique_source_module_path(source: Path, dotted_module: str) -> Path | None:
    parts = dotted_module.strip().split(".")
    if not dotted_module or not all(part.isidentifier() for part in parts):
        return None
    root = source.resolve()
    module_rel = "/".join(parts)
    found: list[Path] = []
    for path in (
        *source.rglob(f"{module_rel}.py"),
        *source.rglob(f"{module_rel}/__init__.py"),
    ):
        if any(
            part.startswith(".") or part in {"site-packages", "node_modules"}
            for part in path.relative_to(source).parts
        ):
            continue
        try:
            resolved = path.resolve()
        except (OSError, RuntimeError):
            continue
        if resolved.is_relative_to(root) and path.is_file():
            found.append(path)
    return found[0] if len(found) == 1 else None


def _inherited_class_mcp_bindings(
    source: Path,
    tree: ast.Module,
    class_scope: tuple[str, ...],
    *,
    depth: int = 0,
    visited: set[tuple[str, tuple[str, ...]]] | None = None,
) -> set[str]:
    """Resolve ``self.<attr> = FastMCP(...)`` bindings inherited from source-defined base classes."""
    from .python_source import parsed, read_module

    if depth > 3:
        return set()
    visited = set() if visited is None else visited
    cls_node = _find_class_at_scope(tree, class_scope)
    if cls_node is None:
        return set()
    _, local_class_bindings, _ = _collect_mcp_server_bindings(tree)
    attrs = {attr for cscope, attr in local_class_bindings if cscope == class_scope}

    imported_symbols: dict[str, tuple[str, str]] = {}
    imported_modules: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            for alias in node.names:
                imported_symbols[alias.asname or alias.name] = (
                    node.module,
                    alias.name,
                )
        elif isinstance(node, ast.Import):
            for alias in node.names:
                imported_modules[alias.asname or alias.name] = alias.name

    for base in cls_node.bases:
        base_name = _dotted_expr_name(base)
        if not base_name:
            continue
        if "." not in base_name:
            # Same-module top-level base class
            base_scope = (base_name,)
            if (".", base_scope) not in visited:
                visited.add((".", base_scope))
                attrs |= _inherited_class_mcp_bindings(
                    source, tree, base_scope, depth=depth + 1, visited=visited
                )
            if base_name in imported_symbols:
                mod_name, sym_name = imported_symbols[base_name]
                sym_scope = (sym_name,)
                if (mod_name, sym_scope) in visited:
                    continue
                visited.add((mod_name, sym_scope))
                mod_path = _unique_source_module_path(source, mod_name)
                if mod_path is not None:
                    base_tree = parsed(read_module(mod_path) or "")
                    if base_tree is not None:
                        attrs |= _inherited_class_mcp_bindings(
                            source, base_tree, sym_scope, depth=depth + 1, visited=visited
                        )
        else:
            prefix, sym_name = base_name.rsplit(".", 1)
            mod_name = imported_modules.get(prefix, prefix)
            sym_scope = (sym_name,)
            if (mod_name, sym_scope) in visited:
                continue
            visited.add((mod_name, sym_scope))
            mod_path = _unique_source_module_path(source, mod_name)
            if mod_path is not None:
                base_tree = parsed(read_module(mod_path) or "")
                if base_tree is not None:
                    attrs |= _inherited_class_mcp_bindings(
                        source, base_tree, sym_scope, depth=depth + 1, visited=visited
                    )
    return attrs


def _mcp_decorator_registered_name(
    decorator: ast.expr,
    func_name: str,
    *,
    enclosing_scope: tuple[str, ...],
    enclosing_class_scope: tuple[str, ...] | None,
    module_bindings: set[str],
    class_self_bindings: set[tuple[tuple[str, ...], str]],
    inherited_self_bindings: set[str],
    local_bindings: dict[tuple[str, ...], set[str]],
) -> str | None:
    """Return the MCP-registered tool name if ``decorator`` is a proven ``FastMCP`` ``.tool`` call."""
    if isinstance(decorator, ast.Call):
        target = decorator.func
        args = decorator.args
        keywords = decorator.keywords
    else:
        target = decorator
        args = []
        keywords = []
    if not isinstance(target, ast.Attribute) or target.attr != "tool":
        return None
    receiver = target.value
    visible_locals: set[str] = set()
    for depth in range(1, len(enclosing_scope) + 1):
        visible_locals.update(local_bindings.get(enclosing_scope[:depth], ()))
    if isinstance(receiver, ast.Name):
        valid_receiver = receiver.id in module_bindings or receiver.id in visible_locals
    elif (
        isinstance(receiver, ast.Attribute)
        and isinstance(receiver.value, ast.Name)
        and receiver.value.id in {"self", "cls"}
        and enclosing_class_scope is not None
    ):
        valid_receiver = (
            (enclosing_class_scope, receiver.attr) in class_self_bindings
            or receiver.attr in inherited_self_bindings
        )
    else:
        valid_receiver = False
    if not valid_receiver:
        return None
    for kw in keywords:
        if kw.arg == "name":
            if isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str):
                return kw.value.value
            return None
    if args:
        if isinstance(args[0], ast.Constant) and isinstance(args[0].value, str):
            return args[0].value
        return None
    return func_name


def _walk_scoped_functions(
    node: ast.AST,
    scope: tuple[str, ...] = (),
    enclosing_class_scope: tuple[str, ...] | None = None,
    *,
    parent_is_function: bool = False,
) -> list[
    tuple[
        tuple[str, ...],
        tuple[str, ...] | None,
        bool,
        ast.FunctionDef | ast.AsyncFunctionDef,
    ]
]:
    found: list[
        tuple[
            tuple[str, ...],
            tuple[str, ...] | None,
            bool,
            ast.FunctionDef | ast.AsyncFunctionDef,
        ]
    ] = []
    for child in ast.iter_child_nodes(node):
        if isinstance(child, ast.ClassDef):
            cls_scope = (*scope, child.name)
            found.extend(
                _walk_scoped_functions(
                    child, cls_scope, cls_scope, parent_is_function=False
                )
            )
        elif isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
            child_scope = (*scope, child.name)
            found.append((child_scope, enclosing_class_scope, parent_is_function, child))
            found.extend(
                _walk_scoped_functions(
                    child,
                    child_scope,
                    enclosing_class_scope,
                    parent_is_function=True,
                )
            )
        else:
            found.extend(
                _walk_scoped_functions(
                    child,
                    scope,
                    enclosing_class_scope,
                    parent_is_function=parent_is_function,
                )
            )
    return found


def mcp_framework_tool(entry: Any, source: Path) -> bool:
    """Whether the source defines a proven MCP/FastMCP ``@<mcp>.tool()`` function matching ``entry``
    (either naming the decorated function directly or naming its direct enclosing registration
    function/method such as ``SimpleMCPServer._register_tools``) for an ``unreachable`` entry."""
    from .python_source import parsed, read_module

    if entry.mode not in {"", "unreachable"} or not entry.module or not entry.callable:
        return False
    module_parts = entry.module.strip().split(".")
    callable_parts = tuple(entry.callable.strip().split("."))
    func_name = callable_parts[-1]
    if not all(part.isidentifier() for part in module_parts) or not all(
        part.isidentifier() for part in callable_parts
    ):
        return False
    if not (_source_imports(source, "fastmcp") or _source_imports(source, "mcp")):
        return False
    path = _unique_source_module_path(source, entry.module)
    if path is None:
        return False
    tree = parsed(read_module(path) or "")
    if tree is None:
        return False
    module_bindings, class_self_bindings, local_bindings = (
        _collect_mcp_server_bindings(tree)
    )
    inherited_cache: dict[tuple[str, ...], set[str]] = {}
    for scope, enclosing_class_scope, parent_is_function, fn in _walk_scoped_functions(
        tree
    ):
        direct_match = fn.name == func_name and (
            len(callable_parts) == 1 or scope[-len(callable_parts) :] == callable_parts
        )
        enclosing_registrar_match = (
            parent_is_function and scope[:-1] == callable_parts
        )
        if not (direct_match or enclosing_registrar_match):
            continue
        inherited_attrs: set[str] = set()
        if enclosing_class_scope is not None:
            if enclosing_class_scope not in inherited_cache:
                inherited_cache[enclosing_class_scope] = _inherited_class_mcp_bindings(
                    source, tree, enclosing_class_scope
                )
            inherited_attrs = inherited_cache[enclosing_class_scope]
        if any(
            _mcp_decorator_registered_name(
                d,
                fn.name,
                enclosing_scope=scope[:-1],
                enclosing_class_scope=enclosing_class_scope,
                module_bindings=module_bindings,
                class_self_bindings=class_self_bindings,
                inherited_self_bindings=inherited_attrs,
                local_bindings=local_bindings,
            )
            == entry.tool
            for d in fn.decorator_list
        ):
            return True
    return False


def _watched_in_source(entry: Any, source: Path) -> bool:
    """Whether an entry with no callable seam still names a module-level function the submitted source defines,
    so the bundle can watch it while the agent runs: mode ``unreachable`` (or unset), a dotted module that resolves
    to a file in the source (or its ``src/``), and that file defining the callable at module level."""
    if entry.mode not in {"", "unreachable"}:
        return False
    return module_defines_top_level_function(source, entry.module.strip(), entry.callable.strip())


def javascript_runtime(contract: AgentContract) -> bool:
    """Whether the contract selects a Node/TypeScript/JavaScript or Bun runtime.

    Intentionally fail-closed: requires an explicit JS/TS/Bun ``runtime.language`` or a
    ``node``/``bun`` launcher (``runs_javascript(...) is True``). Empty-language contracts
    with ambiguous launchers (e.g. ``pnpm``/``npm``/``yarn``) stay out of scope here.
    """
    runtime = contract.runtime
    if runtime is None:
        return False
    from .instrumentation_evidence import runs_javascript

    return runs_javascript(runtime.language, runtime.command) is True


def _script_search_bases(contract: AgentContract, source: Path) -> list[Path]:
    return contract_search_bases(contract, source)


def _script_defined_in_source(
    contract: AgentContract, tool_name: str, entry: Any, source: Path
) -> bool:
    return script_module_defines(
        source,
        _script_search_bases(contract, source),
        entry.module,
        entry.callable,
        tool_name,
    )


def _js_runtime_only_certification(
    tool_name: str, entry: Any, *, binding: ToolBinding | None = None
) -> ToolCertification:
    from .failure_reasons import Binding

    if binding is not None and binding.code is Binding.FACTORY_CREATED:
        reason = (
            f"runs inside the JavaScript agent ({entry.module}:{entry.callable}); "
            f"created inside {entry.callable}() each conversation, so no harness tracer "
            "binds it and its calls are observed only in the agent's responses"
        )
    else:
        reason = (
            f"runs inside the JavaScript agent ({entry.module}:{entry.callable}); "
            "no harness tracer binds it, so its calls are observed only in the agent's responses"
        )
    return ToolCertification(
        tool=tool_name,
        entrypoint_mode=entry.mode or "unreachable",
        probe_mode=ToolProbeMode.RUNTIME_ONLY,
        availability=ToolAvailability.RUNTIME_ONLY,
        schema_validated=True,
        implementation_validated=False,
        reason=reason,
    )


def _source_imports(source: Path, package: str) -> bool:
    """Whether the submitted source's own Python code imports `package`."""
    pattern = re.compile(rf"^\s*(?:from\s+{re.escape(package)}(?:\.|\s)|import\s+{re.escape(package)}\b)", re.M)
    for path in source.rglob("*.py"):
        if any(
            part.startswith(".") or part in {"site-packages", "node_modules"}
            for part in path.relative_to(source).parts
        ):
            continue
        try:
            if pattern.search(path.read_text(encoding="utf-8", errors="ignore")):
                return True
        except OSError:
            continue
    return False


def _source_modules(source: Path, package: str) -> list[Path]:
    """Where the submitted source holds the top-level module or package `package`, outside hidden directories."""
    target_file = f"{package}.py"
    matches: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(source):
        dirnames[:] = [
            name
            for name in sorted(dirnames)
            if not name.startswith(".") and name not in {"site-packages", "node_modules"}
        ]
        current = Path(dirpath)
        try:
            charged_path(current)
        except (OSError, RuntimeError, ValueError):
            continue
        if target_file in filenames:
            matches.append(current / target_file)
        if package in dirnames or package in filenames:
            matches.append(current / package)
    return matches


def _library_the_app_depends_on(source: Path, package: str, found: list[Path]) -> bool:
    """Whether every place the source holds `package` is a distribution of that name (its nearest pyproject names it)
    which another project in the source depends on: a library the app installs, not the app's own code."""
    from packaging.utils import canonicalize_name

    from .generated_runtime import _pyproject_document

    name = canonicalize_name(package)
    owners: set[Path] = set()
    for path in found:
        owner = next(
            (
                folder
                for folder in (path, *path.parents)
                if folder.is_relative_to(source) and (folder / "pyproject.toml").is_file()
            ),
            None,
        )
        project = _pyproject_document(owner / "pyproject.toml").get("project", {}) if owner else {}
        if owner is None or canonicalize_name(str(project.get("name") or "")) != name:
            return False
        owners.add(owner)
    for manifest in source.rglob("pyproject.toml"):
        if manifest.parent in owners or any(part.startswith(".") for part in manifest.relative_to(source).parts):
            continue
        dependencies = _pyproject_document(manifest).get("project", {}).get("dependencies") or []
        if any(
            (match := re.match(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)", item)) and canonicalize_name(match.group(1)) == name
            for item in dependencies
            if isinstance(item, str)
        ):
            return True
    return False


def _http_seam(matches: list[Any]) -> bool:
    """Whether a tool's one entrypoint is an HTTP route of the repository's own backend: the provider calls that route,
    but the backend serves it, so the provider agent does not own the tool."""
    return (
        len(matches) == 1
        and matches[0].mode == "service"
        and bool((matches[0].endpoint or matches[0].service) and matches[0].method)
    )


def _framework_coordination_certification(
    tool_name: str, entrypoint_mode: str, framework: str
) -> ToolCertification:
    if framework == "google.adk":
        reason = (
            f"provided by the agent framework ({framework}) as a sub-agent tool; "
            "not a world action"
        )
    else:
        reason = (
            f"provided by the agent framework ({framework}) "
            "to coordinate its workers; not a world action"
        )
    return ToolCertification(
        tool=tool_name,
        entrypoint_mode=entrypoint_mode,
        probe_mode=ToolProbeMode.RUNTIME_ONLY,
        availability=ToolAvailability.RUNTIME_ONLY,
        schema_validated=True,
        implementation_validated=False,
        reason=reason,
    )


def certify_tool_inventory(
    contract: AgentContract,
    bundle_dir: Path,
    *,
    external_provider: bool,
    source: Path | None = None,
    native_observation: bool = False,
) -> ToolCertificationReport:
    """Classify every declared tool, rejecting missing or ambiguous implementation seams.

    With ``source``, a voice worker that owns its tools needs no entrypoint for a tool its
    source defines; one it does not define is rejected.
    """

    entries: dict[str, list[Any]] = {}
    for entry in contract.tool_entrypoints:
        entries.setdefault(entry.tool, []).append(entry)
    defined: set[str] | None = None
    adk_tools = adk_agent_tool_lookup(source) if source is not None else None

    results: list[ToolCertification] = []
    is_js = javascript_runtime(contract)
    js_bindings: dict[str, Any] | None = None
    for tool in contract.tools:
        matches = entries.get(tool.name, [])
        if external_provider and not _http_seam(matches):
            results.append(
                ToolCertification(
                    tool=tool.name,
                    entrypoint_mode="provider",
                    probe_mode=ToolProbeMode.RUNTIME_ONLY,
                    availability=ToolAvailability.RUNTIME_ONLY,
                    schema_validated=True,
                    implementation_validated=False,
                    reason="implementation is owned by the connected provider agent",
                )
            )
            continue
        if not matches and source is not None and runtime_owns_tools(contract):
            if defined is None:
                from .source_tool_evidence import defined_tool_names

                defined = defined_tool_names(source)
            found = tool.name in defined
            results.append(
                ToolCertification(
                    tool=tool.name,
                    entrypoint_mode="runtime" if found else "missing",
                    probe_mode=ToolProbeMode.RUNTIME_ONLY,
                    availability=(
                        ToolAvailability.RUNTIME_ONLY
                        if found
                        else ToolAvailability.REJECTED
                    ),
                    schema_validated=True,
                    implementation_validated=False,
                    reason=(
                        "the submitted voice worker runs this tool; effects are captured "
                        "during calls"
                        if found
                        else f"the submitted source defines no {tool.name}"
                    ),
                )
            )
            continue
        if len(matches) != 1:
            if (
                not matches
                and source is not None
                and (
                    coordination_framework := framework_coordination(
                        tool, None, contract, source, adk_tools=adk_tools
                    )
                )
            ):
                results.append(
                    _framework_coordination_certification(
                        tool.name, "framework", coordination_framework
                    )
                )
                continue
            results.append(
                ToolCertification(
                    tool=tool.name,
                    entrypoint_mode="missing" if not matches else "ambiguous",
                    probe_mode=ToolProbeMode.RUNTIME_ONLY,
                    availability=ToolAvailability.REJECTED,
                    schema_validated=True,
                    implementation_validated=False,
                    reason=(
                        "no implementation entrypoint was discovered"
                        if not matches
                        else "multiple implementation entrypoints were discovered"
                    ),
                )
            )
            continue

        entry = matches[0]
        if native_observation and entry.mode in {"import", "construct", "service"}:
            if entry.mode == "service":
                declared = bool(
                    (entry.endpoint.strip() or entry.service.strip()) and entry.method.strip()
                )
            else:
                declared = bool(
                    entry.module.strip()
                    and entry.callable.strip()
                    and (entry.mode != "construct" or entry.factory.strip())
                )
            results.append(
                ToolCertification(
                    tool=tool.name,
                    entrypoint_mode=entry.mode,
                    probe_mode=ToolProbeMode.RUNTIME_ONLY,
                    availability=(
                        ToolAvailability.RUNTIME_ONLY if declared else ToolAvailability.REJECTED
                    ),
                    schema_validated=True,
                    implementation_validated=False,
                    reason=(
                        "native implementation is declared; execution is observed only in agent responses"
                        if declared else "native implementation declaration is incomplete"
                    ),
                )
            )
        elif source is not None and (
            coordination_framework := framework_coordination(
                tool, entry, contract, source, adk_tools=adk_tools
            )
        ):
            # Framework-provided tool (an async sub-agent launch/check or ADK AgentTool): it has no
            # world code to compile and touches no table; its calls are observed in the run.
            results.append(
                _framework_coordination_certification(
                    tool.name, entry.mode, coordination_framework
                )
            )
        elif entry.mode in {"import", "construct"}:
            handler = bundle_dir / "handlers" / f"{tool.name}.py"
            reachable = handler.is_file() and not handler.is_symlink()
            if not reachable and is_js and source is not None and _script_defined_in_source(
                contract, tool.name, entry, source
            ):
                if js_bindings is None:
                    from .tool_binding import tool_bindings

                    js_bindings = tool_bindings(contract, source)
                results.append(
                    _js_runtime_only_certification(
                        tool.name, entry, binding=js_bindings.get(tool.name)
                    )
                )
            else:
                results.append(
                    ToolCertification(
                        tool=tool.name,
                        entrypoint_mode=entry.mode,
                        probe_mode=ToolProbeMode.DISPOSABLE_WORLD,
                        availability=(
                            ToolAvailability.CERTIFIED
                            if reachable
                            else ToolAvailability.REJECTED
                        ),
                        schema_validated=True,
                        implementation_validated=reachable,
                        reason=(
                            "compiled source handler is present; effects run in a disposable world"
                            if reachable
                            else "compiled source handler is absent from the bundle"
                        ),
                    )
                )
        elif entry.mode == "service" and (entry.endpoint or entry.service) and entry.method:
            results.append(
                ToolCertification(
                    tool=tool.name,
                    entrypoint_mode=entry.mode,
                    probe_mode=ToolProbeMode.RUNTIME_ONLY,
                    availability=ToolAvailability.RUNTIME_ONLY,
                    schema_validated=True,
                    implementation_validated=True,
                    reason="service seam is declared; semantic effects are captured during calls",
                )
            )
        elif (
            source is not None
            and is_js
            and entry.mode in {"", "unreachable"}
            and _script_defined_in_source(contract, tool.name, entry, source)
        ):
            if js_bindings is None:
                from .tool_binding import tool_bindings

                js_bindings = tool_bindings(contract, source)
            results.append(
                _js_runtime_only_certification(
                    tool.name, entry, binding=js_bindings.get(tool.name)
                )
            )
        elif source is not None and not is_js and traced_framework_tool(entry, source):
            # The SDK traces tools created inside factories as well as module-level
            # functions. Use the same source evidence as the initial build gate;
            # their execution still has to be observed in the real agent process.
            results.append(
                ToolCertification(
                    tool=tool.name,
                    entrypoint_mode=entry.mode,
                    probe_mode=ToolProbeMode.RUNTIME_ONLY,
                    availability=ToolAvailability.RUNTIME_ONLY,
                    schema_validated=True,
                    implementation_validated=False,
                    reason="the Agents SDK runs this source-defined tool; calls are traced during runs",
                )
            )
        elif source is not None and not is_js and _watched_in_source(entry, source):
            # A tool the agent runs inside its own process with no seam the harness can call on its own (a function
            # a framework wraps in its own tool object): the bundle watches the named callable while the agent runs,
            # so its calls and effects are observed in the run, not probed here.
            results.append(
                ToolCertification(
                    tool=tool.name,
                    entrypoint_mode=entry.mode or "unreachable",
                    probe_mode=ToolProbeMode.RUNTIME_ONLY,
                    availability=ToolAvailability.RUNTIME_ONLY,
                    schema_validated=True,
                    implementation_validated=False,
                    reason=f"runs inside the agent ({entry.module}.{entry.callable}); its calls are watched in the run",
                )
            )
        elif source is not None and not is_js and mcp_framework_tool(entry, source):
            # A FastMCP/MCP @*.tool() function registered inside a class method or factory
            # (e.g. SimpleMCPServer._register_tools): not a module-level callable, so it cannot be
            # imported standalone, but it is a real source-defined MCP tool observed at runtime.
            results.append(
                ToolCertification(
                    tool=tool.name,
                    entrypoint_mode=entry.mode or "unreachable",
                    probe_mode=ToolProbeMode.RUNTIME_ONLY,
                    availability=ToolAvailability.RUNTIME_ONLY,
                    schema_validated=True,
                    implementation_validated=False,
                    reason=(
                        f"registered on an MCP server inside {entry.module} ({entry.callable}); "
                        "calls are observed at runtime"
                    ),
                )
            )
        else:
            results.append(
                ToolCertification(
                    tool=tool.name,
                    entrypoint_mode=entry.mode or "unreachable",
                    probe_mode=ToolProbeMode.RUNTIME_ONLY,
                    availability=ToolAvailability.REJECTED,
                    schema_validated=True,
                    implementation_validated=False,
                    reason="tool has no runnable implementation seam",
                )
            )

    # Entrypoints not grounded in a declared tool are also a contract mismatch.
    declared = {tool.name for tool in contract.tools}
    for name in sorted(set(entries) - declared):
        results.append(
            ToolCertification(
                tool=name,
                entrypoint_mode="orphan",
                probe_mode=ToolProbeMode.RUNTIME_ONLY,
                availability=ToolAvailability.REJECTED,
                schema_validated=False,
                implementation_validated=False,
                reason="implementation entrypoint has no declared tool contract",
            )
        )
    return ToolCertificationReport.create(results)



# The runtime capability a trainer's door calls for a `service` tool: the agent's own tools service.
TOOLS_SERVICE = "tools_api"
# The door (`chat_door`) has no MCP route yet, so a tool only an MCP Toolbox serves cannot be played through it. The one
# place that rule lives: what a sandbox offers a trainer and what the audit script reports both read it here.
_TOOLBOX_NOT_CALLED = "an MCP Toolbox serves it, and a trainer's door does not call a toolbox yet"


def drivable_tools(
    contract: AgentContract, certification: ToolCertificationReport, endpoints: Mapping[str, RuntimeEndpoint]
) -> dict[str, str | None]:
    """Each contract tool, mapped to None when a driver outside the agent can play it and otherwise to why not.

    Drivable: a tool whose sealed handler runs in a world we own (`serves_external_driver`'s own rule), and a `service`
    tool with a route of its own, which the door forwards to the runtime's tools service (`tools_api`). Everything else
    runs inside the agent's own process or the provider's, or is served by an MCP Toolbox the door does not call yet:
    playing it would be acknowledged with nothing changed in the world."""
    from .live_proof import outside_the_agent, served_by_toolbox

    rows = {row.tool: row for row in certification.tools}
    blocked = {row.tool for row in certification.external_driver_blockers}
    toolbox = served_by_toolbox(endpoints) & outside_the_agent(contract)
    verdicts: dict[str, str | None] = {}
    for name in sorted(contract.tool_names()):
        row = rows.get(name)
        entry = contract.entry_for(name)
        route = str(entry.endpoint or "").strip("/") if entry is not None and entry.mode == "service" else ""
        if row is None:
            verdicts[name] = "the tool certification has no row for it"
        elif name not in blocked:
            verdicts[name] = None
        elif row.availability is ToolAvailability.REJECTED:
            verdicts[name] = row.reason
        elif not route:
            if name in toolbox:
                verdicts[name] = _TOOLBOX_NOT_CALLED
            elif entry is not None and entry.mode == "service":
                verdicts[name] = f"{row.reason}; its entry names no route, so the door has nothing to call"
            else:
                verdicts[name] = f"{row.reason}; the agent's tools service does not serve it"
        elif TOOLS_SERVICE not in endpoints:
            verdicts[name] = f"{row.reason}; no tools service in the runtime serves it"
        elif "{" in route:
            verdicts[name] = f"its route /{route} takes a path parameter, which only a handler could fill"
        else:
            verdicts[name] = None
    return verdicts


def compare_declared_tables(
    report: ToolCertificationReport, contract: AgentContract, proofs: Mapping[str, Any]
) -> tuple[ToolCertificationReport, list[str]]:
    """Each tool's declared `tables_changed` against the tables its scenarios' proof runs changed. A proof run counts
    for a tool only when that tool was the one tool that wrote in it; any other run that changed tables is skipped and
    named. A changed table the tool does not declare is flagged in its row's reason, its availability unchanged."""
    reads = {
        entry.tool
        for entry in contract.tool_entrypoints
        if entry.effect == "read" or (entry.effect != "write" and entry.method.upper() in READ_METHODS)
    }
    changed_by: dict[str, set[str]] = {}
    skipped: list[str] = []
    for key, proof in sorted(proofs.items()):
        trial = proof.get("trial") if isinstance(proof, Mapping) else None
        if not isinstance(trial, Mapping) or not trial.get("changed"):
            continue
        writers = sorted({str(name) for name in trial.get("calls") or () if name not in reads})
        if trial.get("unattributable"):
            skipped.append(f"{key}: {trial['unattributable']}")
        elif len(writers) != 1:
            skipped.append(f"{key}: {len(writers)} tools wrote in it, so no one tool changed its tables")
        else:
            changed_by.setdefault(writers[0], set()).update(str(name) for name in trial["changed"])
    declared = {tool.name: set(tool.tables_changed) for tool in contract.tools}
    rows = []
    for row in report.tools:
        undeclared = sorted(changed_by.get(row.tool, set()) - declared.get(row.tool, set()))
        if undeclared:
            row = row.model_copy(
                update={
                    "reason": f"{row.reason}; its proof runs changed {', '.join(undeclared)}, "
                    "which its declared tables_changed does not list"
                }
            )
        rows.append(row)
    return ToolCertificationReport.create(rows), skipped


def certification_source(contract: AgentContract, source: Path) -> Path:
    """The source tree ``certify_tool_inventory`` inspects for ``contract``.

    When the contract records a source subfolder, scope to the installable component that
    the agent's runtime imports from (its folder or enclosing project); otherwise use the
    repository root as given. Shared between contract-save checks and runtime validation so
    both inspect the exact same tree.
    """
    from .bundle_author_v2 import _runtime_component
    from .source_folder import contract_folder

    folder = contract_folder(contract)
    if not folder:
        return source
    return _runtime_component(
        source.resolve(),
        folder,
        python_project=not javascript_runtime(contract),
    )


def _unseamed_tool_message(
    row: ToolCertification,
    entry_count: int,
    *,
    runtime_owned: bool,
    scoped: Path,
    source_root: Path,
) -> str:
    name = row.tool
    if row.entrypoint_mode == "ambiguous":
        return (
            f"tool[{name}]:several-entrypoints — {entry_count} tool_entrypoints entries name "
            f"{name}; certification accepts exactly one per tool. Keep the one the running agent "
            "calls and delete the others."
        )
    if runtime_owned:
        try:
            rel = scoped.resolve().relative_to(source_root.resolve()).as_posix()
        except ValueError:
            rel = "."
        scope_label = rel if rel and rel != "." else "the repository root"
        return (
            f"tool[{name}]:not-in-source — this agent's own process runs its tools, and nothing "
            f'in {scope_label} defines {name} as a function or name="{name}". Use the name the '
            "source gives the tool, or remove it from tools."
        )
    return (
        f"tool[{name}]:no-entrypoint — every tool in tools needs exactly one tool_entrypoints "
        f"entry, and {name} has none; the build would fail at certification after its worlds and "
        f'scenarios are written. If the model calls {name} as a tool, add {{"tool": "{name}", '
        '"mode": "import", "module": "<dotted module the agent\'s process imports>", "callable": '
        f'"{name}"}} (or mode "unreachable" with the same module and callable when a framework '
        f"wraps it in its own tool object, or mode \"service\" for an HTTP endpoint). If {name} "
        "is not a tool the model calls — a workflow or graph node, a router, a callback, or an "
        "internal helper — remove it from tools."
    )


def unseamed_tool_problems(contract: AgentContract, source: Path) -> list[str]:
    """Return refusal messages for declared tools that ``certify_tool_inventory`` would reject
    as missing or ambiguous.

    Delegates directly to ``certify_tool_inventory`` on only the tools whose entrypoint count
    is not 1, over ``certification_source(contract, source)``, so the contract save gate and
    runtime certification cannot diverge.
    """
    from collections import Counter

    from .bundle_author_v2 import BundleAuthorError

    runtime_owned = runtime_owns_tools(contract)
    # A voice contract saved before a runtime command/dockerfile/install is authored may gain
    # one during runtime-plan repair, at which point runtime_owns_tools() accepts source-defined
    # tools without entrypoints. Similarly, defined_tool_names() only inspects Python source
    # today, so a JS/TS runtime-owned-tools agent would have real tools refused as not-in-source
    # (tempting the reading model to drop them). In both cases only refuse duplicate entrypoints
    # here; certification still handles missing tools against the final bundle contract.
    skip_missing = (contract.modality == "voice" and not runtime_owned) or (
        runtime_owned and javascript_runtime(contract)
    )
    counts = Counter(entry.tool for entry in contract.tool_entrypoints)
    suspects = [
        tool
        for tool in contract.tools
        if counts[tool.name] > 1 or (counts[tool.name] == 0 and not skip_missing)
    ]
    if not suspects:
        return []
    names = {tool.name for tool in suspects}
    try:
        scoped = certification_source(contract, source)
    except BundleAuthorError:
        return []
    narrowed = contract.model_copy(
        update={
            "tools": suspects,
            "tool_entrypoints": [
                entry for entry in contract.tool_entrypoints if entry.tool in names
            ],
        }
    )
    # bundle_dir is unused for missing/ambiguous rows: only a tool with 1 entry probes handlers.
    report = certify_tool_inventory(
        narrowed,
        scoped,
        external_provider=False,
        source=scoped,
    )
    rejected_rows = sorted(
        (
            row
            for row in report.tools
            if row.availability is ToolAvailability.REJECTED
            and row.entrypoint_mode in {"ambiguous", "missing"}
        ),
        key=lambda row: row.tool,
    )
    return [
        _unseamed_tool_message(
            row,
            counts[row.tool],
            runtime_owned=runtime_owned,
            scoped=scoped,
            source_root=source,
        )
        for row in rejected_rows
    ]


__all__ = [
    "TOOL_CERTIFICATION_SCHEMA_VERSION",
    "ToolAvailability",
    "ToolCertification",
    "ToolCertificationReport",
    "ToolProbeMode",
    "certification_source",
    "certify_tool_inventory",
    "compare_declared_tables",
    "drivable_tools",
    "unseamed_tool_problems",
]
