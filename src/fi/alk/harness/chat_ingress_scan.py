"""Whether a repository has another chat entry when its declared callable cannot be filled."""

from __future__ import annotations

import ast
import inspect
import os
from pathlib import Path
from typing import Any

from .backends.files import secret_text
from .bundle_author_v2 import (
    _callable_import_roots,
    _iter_callable_scope_stmts,
    _target_names,
)
from .contract import AgentContract
from .runtime_repair import (
    _BUILTIN_NAMES,
    _REPL_SKIPPED_DIRS,
    _STDLIB_CONFIG_MODULES,
    _chat_ingress_scope,
    _has_cli_or_input_handling,
    _repo_has_alternative_chat_ingress,
)
from .runtime_selection import COMPOSE_FILE_NAMES


_HAYHOOKS_WRAPPER_BASE = "BasePipelineWrapper"
_INERT_CLASS_BASES = _BUILTIN_NAMES | {
    _HAYHOOKS_WRAPPER_BASE,
    "ABC",
    "BaseModel",
    "BaseSettings",
    "Enum",
    "Generic",
    "IntEnum",
    "NamedTuple",
    "Protocol",
    "StrEnum",
    "TypedDict",
}
_INERT_CLASS_DECORATORS = frozenset(
    {"dataclass", "final", "runtime_checkable", "total_ordering"}
)
_PROPERTY_DECORATORS = frozenset({"cached_property", "deleter", "property", "setter"})
_SIGNATURE_KEEPING_DECORATORS = frozenset(
    {"abstractmethod", "cache", "classmethod", "lru_cache", "override", "staticmethod"}
)
_DATA_MODULES = (_STDLIB_CONFIG_MODULES - {"functools"}) | {
    "datetime",
    "decimal",
    "enum",
    "math",
    "pydantic_settings",
    "tempfile",
    "threading",
    "time",
    "uuid",
}
_DATA_NAMES = frozenset(
    {
        "__doc__",
        "__file__",
        "__name__",
        "bool",
        "bytes",
        "dict",
        "float",
        "frozenset",
        "int",
        "len",
        "list",
        "max",
        "min",
        "open",
        "range",
        "set",
        "sorted",
        "str",
        "sum",
        "tuple",
    }
)
_OTHER_INGRESS_FILES = frozenset(
    {"langgraph.json", "package.json", *COMPOSE_FILE_NAMES}
)


def _ast_base_name(expr: ast.expr) -> str | None:
    if isinstance(expr, (ast.Call, ast.Subscript)):
        expr = expr.func if isinstance(expr, ast.Call) else expr.value
    if isinstance(expr, ast.Name):
        return expr.id
    if isinstance(expr, ast.Attribute):
        return expr.attr
    return None


def _ast_signature(args: ast.arguments, *, bound: bool) -> inspect.Signature:
    """The signature ``inspect`` reads from the live callable, built from its source."""

    def parameter(
        arg: ast.arg, kind: Any, default: ast.expr | None = None
    ) -> inspect.Parameter:
        value: Any = inspect.Parameter.empty
        if default is not None:
            try:
                value = ast.literal_eval(default)
            except (TypeError, ValueError):
                value = default
        return inspect.Parameter(
            arg.arg,
            kind,
            default=value,
            annotation=(
                inspect.Parameter.empty
                if arg.annotation is None
                else ast.unparse(arg.annotation)
            ),
        )

    positional = [
        *((arg, inspect.Parameter.POSITIONAL_ONLY) for arg in args.posonlyargs),
        *((arg, inspect.Parameter.POSITIONAL_OR_KEYWORD) for arg in args.args),
    ]
    defaults = [None] * (len(positional) - len(args.defaults)) + list(args.defaults)
    params = [
        parameter(arg, kind, default)
        for (arg, kind), default in zip(positional, defaults)
    ]
    if bound:
        params = params[1:]
    if args.vararg is not None:
        params.append(parameter(args.vararg, inspect.Parameter.VAR_POSITIONAL))
    params.extend(
        parameter(arg, inspect.Parameter.KEYWORD_ONLY, default)
        for arg, default in zip(args.kwonlyargs, args.kw_defaults)
    )
    if args.kwarg is not None:
        params.append(parameter(args.kwarg, inspect.Parameter.VAR_KEYWORD))
    return inspect.Signature(params)


def _adapter_delivers_message(
    name: str, signature: inspect.Signature, *, hayhooks: bool = False
) -> bool:
    """Whether the callback adapter's own planner can call ``name`` with the user's message."""
    from .callback_http_adapter import (
        _HAYHOOKS_RUN_METHODS,
        _PROBE_PAYLOAD,
        _can_fill_with_introspection,
        _plan_hayhooks_call,
        _plan_introspection_call,
    )

    def target(*_args: Any, **_kwargs: Any) -> None: ...

    target.__name__ = name
    target.__signature__ = signature
    if hayhooks and name in _HAYHOOKS_RUN_METHODS:
        plan = _plan_hayhooks_call(target, _PROBE_PAYLOAD, name, probe=True)
        if plan is None or not (plan[0] or plan[1]):
            return False
        return plan[2] != "none" or any(
            param.kind in (param.VAR_POSITIONAL, param.VAR_KEYWORD)
            for param in signature.parameters.values()
        )
    return _can_fill_with_introspection(target) and any(
        _plan_introspection_call(signature, target, _PROBE_PAYLOAD, probe=True)
    )


def _function_may_take_message(
    fn: ast.FunctionDef | ast.AsyncFunctionDef,
    *,
    is_method: bool = False,
    hayhooks: bool = False,
) -> bool:
    """Whether the adapter can fill ``fn``; True too when its signature is not known from source."""
    decorators = {_ast_base_name(decorator) for decorator in fn.decorator_list}
    if decorators & _PROPERTY_DECORATORS:
        return False
    if decorators - _SIGNATURE_KEEPING_DECORATORS:
        return True
    positional = [*fn.args.posonlyargs, *fn.args.args]
    if not is_method or "staticmethod" in decorators:
        bindings = [False]
    elif "classmethod" in decorators or (positional and positional[0].arg == "self"):
        bindings = [True]
    else:
        # The adapter calls ``Class.method`` unbound unless its first parameter is ``self``.
        bindings = [True, False]
    try:
        return any(
            _adapter_delivers_message(
                fn.name, _ast_signature(fn.args, bound=bound), hayhooks=hayhooks
            )
            for bound in bindings
        )
    except ValueError:
        return True


def _is_plain_data(value: ast.expr, data: set[str]) -> bool:
    """Whether ``value`` is known from source to be data, so never an agent or a callable."""
    if isinstance(value, ast.Name):
        return value.id in data
    if isinstance(value, ast.Call):
        return _is_plain_data(value.func, data)
    if isinstance(
        value, (ast.Attribute, ast.Await, ast.NamedExpr, ast.Starred, ast.Subscript)
    ):
        return _is_plain_data(value.value, data)
    if isinstance(value, ast.BinOp):
        return _is_plain_data(value.left, data) and _is_plain_data(value.right, data)
    if isinstance(value, ast.BoolOp):
        return all(_is_plain_data(item, data) for item in value.values)
    if isinstance(value, ast.IfExp):
        return _is_plain_data(value.body, data) and _is_plain_data(value.orelse, data)
    return not isinstance(value, ast.Lambda)


def _assignment_may_hold_entry(
    stmt: ast.Assign | ast.AnnAssign,
    data: set[str],
    definitions: set[str],
    classes: set[str],
) -> bool:
    """Whether a public name is bound to an unknown value; names bound to data join ``data``."""
    if stmt.value is None:
        return False
    targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
    names = {name for target in targets for name in _target_names(target)}
    unpacked = any(isinstance(target, (ast.List, ast.Tuple)) for target in targets)
    values = (
        stmt.value.elts
        if unpacked and isinstance(stmt.value, (ast.List, ast.Tuple))
        else [stmt.value]
    )
    if all(_is_plain_data(value, data) for value in values):
        data |= names
        return False
    data -= names
    if all(
        _is_plain_data(value, data)
        or (isinstance(value, ast.Name) and value.id in definitions)
        or (
            isinstance(value, ast.Call)
            and isinstance(value.func, ast.Name)
            and value.func.id in classes
        )
        for value in values
    ):
        return False
    return any(not name.startswith("_") for name in names)


def _class_may_take_message(
    cls: ast.ClassDef,
    classes: dict[str, ast.ClassDef],
    data: set[str],
    *,
    skipped: frozenset[str] = frozenset(),
) -> bool:
    """Whether a method of ``cls`` may be fillable; True too for a base or metaclass not known here."""
    lineage: list[ast.ClassDef] = []
    base_names: set[str | None] = set()
    pending = [cls]
    while pending:
        current = pending.pop(0)
        if current in lineage:
            continue
        lineage.append(current)
        if {
            _ast_base_name(decorator) for decorator in current.decorator_list
        } - _INERT_CLASS_DECORATORS or any(
            keyword.arg == "metaclass" and _ast_base_name(keyword.value) != "ABCMeta"
            for keyword in current.keywords
        ):
            return True
        for base in current.bases:
            name = _ast_base_name(base)
            if name in classes and classes[name] is not current:
                pending.append(classes[name])
            elif name in _INERT_CLASS_BASES:
                base_names.add(name)
            else:
                return True
    seen = set(skipped)
    for current in lineage:
        scope = list(_iter_callable_scope_stmts(current.body))
        fields = set(data)
        for item in scope:
            if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if item.name in seen or (
                    item.name.startswith("_") and item.name != "__call__"
                ):
                    continue
                if _function_may_take_message(
                    item, is_method=True, hayhooks=_HAYHOOKS_WRAPPER_BASE in base_names
                ):
                    return True
            elif isinstance(item, ast.ClassDef):
                if (
                    current is cls
                    and not item.name.startswith("_")
                    and _class_may_take_message(item, classes, data)
                ):
                    return True
            elif isinstance(
                item, (ast.Assign, ast.AnnAssign)
            ) and _assignment_may_hold_entry(item, fields, set(), set(classes)):
                return True
        seen |= {
            item.name
            for item in scope
            if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
    return False


def _module_may_take_message(
    tree: ast.Module,
    *,
    failed_class: str = "",
    failed_methods: frozenset[str] = frozenset(),
) -> bool:
    """Whether a module may take a message as a callable or a CLI, beyond the failed methods."""
    if _has_cli_or_input_handling(tree):
        return True
    scope = list(_iter_callable_scope_stmts(tree.body))
    classes = {stmt.name: stmt for stmt in scope if isinstance(stmt, ast.ClassDef)}
    public_classes = {name for name in classes if not name.startswith("_")}
    definitions = public_classes | {
        stmt.name
        for stmt in scope
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef))
        and not stmt.name.startswith("_")
    }
    data = set(_DATA_NAMES - definitions)
    for stmt in scope:
        if isinstance(stmt, ast.Import):
            data |= {
                alias.asname or alias.name.split(".", 1)[0]
                for alias in stmt.names
                if alias.name.split(".", 1)[0] in _DATA_MODULES
            }
        elif isinstance(stmt, ast.ImportFrom):
            if any(
                alias.name == "*"
                or (
                    alias.name.startswith("_")
                    and not (alias.asname or alias.name).startswith("_")
                )
                for alias in stmt.names
            ):
                return True
            names = {alias.asname or alias.name for alias in stmt.names}
            if not stmt.level and (stmt.module or "").split(".", 1)[0] in _DATA_MODULES:
                data |= names
            else:
                data -= names
        elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if stmt.name == "__getattr__" or (
                not stmt.name.startswith("_") and _function_may_take_message(stmt)
            ):
                return True
        elif isinstance(stmt, ast.ClassDef):
            if not stmt.name.startswith("_") and _class_may_take_message(
                stmt,
                classes,
                data,
                skipped=failed_methods if stmt.name == failed_class else frozenset(),
            ):
                return True
        elif isinstance(
            stmt, (ast.Assign, ast.AnnAssign)
        ) and _assignment_may_hold_entry(stmt, data, definitions, public_classes):
            return True
    return False


def _parsed_module(path: Path) -> ast.Module | None:
    """The module's tree, or None when it is too large, unreadable or not valid Python here."""
    try:
        if path.stat().st_size > 1_000_000:
            return None
        return ast.parse(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, RecursionError, SyntaxError, ValueError):
        return None


def has_alternative_ingress_for_unfillable_callable(
    source_root: Path,
    contract: AgentContract,
    *,
    failed_methods: frozenset[str] = frozenset(),
) -> bool:
    """Return False only when static inspection proves no alternative chat ingress exists.

    The callback adapter's own planner decides what is fillable. Returns True, so the repair runs,
    whenever the contract is not an explicit in-repo Python callable, another HTTP, CLI, Compose,
    Node, LangGraph or callable entrypoint exists, or part of the source cannot be judged.
    """
    from .bundle_author_v2 import verify_callable_entrypoint

    runtime = contract.runtime
    if (
        contract.modality != "chat"
        or runtime is None
        or runtime.interface is None
        or runtime.interface.kind != "callable"
    ):
        return True
    entrypoint = (runtime.interface.entrypoint or "").strip()
    if ":" not in entrypoint:
        return True
    root = source_root.resolve()
    agent_root, callable_folder = _chat_ingress_scope(root, runtime)
    if not agent_root.is_relative_to(root) or not agent_root.is_dir():
        return True
    entrypoint_path, err = verify_callable_entrypoint(
        callable_folder, entrypoint, root=root
    )
    if (
        err is not None
        or entrypoint_path is None
        or not entrypoint_path.is_relative_to(agent_root)
        or secret_text(entrypoint_path.relative_to(root).as_posix())
    ):
        return True
    tree = _parsed_module(entrypoint_path)
    failed_class, *method_path = entrypoint.split(":", 1)[1].split(".")
    if (
        tree is None
        or not any(
            isinstance(stmt, ast.ClassDef) and stmt.name == failed_class
            for stmt in tree.body
        )
        or _module_may_take_message(
            tree,
            failed_class=failed_class,
            failed_methods=failed_methods | {"setup", *method_path[:1]},
        )
    ):
        return True

    unreadable_folders: list[OSError] = []
    folders = [
        agent_root,
        *(
            folder
            for folder in _callable_import_roots(callable_folder, root)
            if not folder.is_relative_to(agent_root)
        ),
    ]
    for folder in folders:
        for directory, subdirectories, filenames in os.walk(
            folder, onerror=unreadable_folders.append
        ):
            subdirectories[:] = sorted(
                name
                for name in subdirectories
                if name not in _REPL_SKIPPED_DIRS
                and not name.startswith(".")
                and not (Path(directory) / name).is_symlink()
            )
            if not _OTHER_INGRESS_FILES.isdisjoint(filenames):
                return True
            for filename in sorted(filenames):
                if (
                    not filename.endswith(".py")
                    or filename.startswith("test_")
                    or filename.endswith("_test.py")
                    or filename == "conftest.py"
                ):
                    continue
                candidate = (Path(directory) / filename).resolve()
                if (
                    candidate == entrypoint_path
                    or not candidate.is_relative_to(root)
                    or secret_text(candidate.relative_to(root).as_posix())
                ):
                    continue
                other_tree = _parsed_module(candidate)
                if other_tree is None or _module_may_take_message(other_tree):
                    return True
    return bool(unreadable_folders) or _repo_has_alternative_chat_ingress(
        root, agent_root, callable_folder, entrypoint_path
    )
