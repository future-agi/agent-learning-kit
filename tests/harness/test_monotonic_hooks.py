"""AST allowlist gate enforcing monotonic boundaries for adaptation levers."""

from __future__ import annotations

import ast
import functools
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

import pytest

SRC_ROOT = Path(__file__).resolve().parents[2] / "src"
FI_ROOT = SRC_ROOT / "fi"
HARNESS_ROOT = FI_ROOT / "alk" / "harness"
HARNESS_PKG = "fi.alk.harness"

ALLOWED: dict[tuple[str, str], frozenset[str]] = {
    ("authoring_runtime_validation.py", "_validate_and_repair"): frozenset(
        {"kit_adapt.adapt", "kit_adapt.AdaptContext"}
    ),
    # Early refusal checks, without running any adapter, whether one applies to
    # a source refusal so validation can defer to attempt 1 instead of refusing early.
    ("authoring_runtime_validation.py", "early_readiness_refusal"): frozenset(
        {"kit_adapt.applicable", "kit_adapt.AdaptContext"}
    ),
    ("bundle_author_v2.py", "_adopted_seed_sql"): frozenset({"live.captured"}),
    ("bundle_author_v2.py", "_generic_postgres_seed_artifacts"): frozenset(
        {"live.captured"}
    ),
    ("process_runtime.py", "build_process_trees"): frozenset(
        {"install_ladder.for_context"}
    ),
    ("bundle_author_v2.py", "_author_bundle_v2_impl"): frozenset(
        {"install_ladder.promote", "observe.promote"}
    ),
    # A proof reads, without running anything, whether the bundle adopts a live
    # schema and which capture it would accept; it never captures or adapts.
    ("prove.py", "_captures_live_schema"): frozenset({"live.detect"}),
    ("prove.py", "_hosted_schema"): frozenset({"live.captured", "live.CAPTURED"}),
}
GUARDED_MODULES = ("kit_adapt", "source_schema.live", "install_ladder", "observe")
RUN_TIME_FILES = (
    "hosted_entrypoint.py",
    "call_runner.py",
    "chat_call_runner.py",
    "hosted_scheduler.py",
    "world/",
)

_BUNDLE_AUTHOR_ALLOWED_REFS = frozenset(
    {"live.captured", "live.CAPTURED", "install_ladder.promote", "observe.promote"}
)
_GUARDED_FQNS: dict[str, str] = {
    f"{HARNESS_PKG}.{mod}": mod.rsplit(".", 1)[-1] for mod in GUARDED_MODULES
}
_GUARDED_SHORT_NAMES: tuple[str, ...] = tuple(_GUARDED_FQNS.values())
_UNIQUE_GUARDED_NAMES = frozenset({"kit_adapt", "install_ladder"})
_GUARDED_FILENAMES: dict[str, tuple[str, str]] = {
    f"{short}.py": (guarded_fqn, short) for guarded_fqn, short in _GUARDED_FQNS.items()
}
_GUARDED_SEGMENT_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:kit_adapt|install_ladder|observe|source_schema\.live)(?![A-Za-z0-9_])"
)
_RELATIVE_GUARDED_LITERAL_RE = re.compile(
    r"^\.+(?:kit_adapt|install_ladder|observe|source_schema\.live)(?:\.|$)"
)
_IMPORT_GUARDED_LITERAL_RE = re.compile(
    r"\b(?:from\s+[.\w]+\s+import|import)\s+[^\n;]*(?<![A-Za-z0-9_])"
    r"(?:kit_adapt|install_ladder|observe|source_schema\.live)(?![A-Za-z0-9_])"
)
_MAX_REEXPORT_HOPS = 16
_DYNAMIC_IMPORT_TARGETS = frozenset(
    {"importlib.import_module", "builtins.__import__", "__import__"}
)
_GETATTR_TARGETS = frozenset({"getattr", "builtins.getattr"})
_VARS_TARGETS = frozenset({"vars", "builtins.vars"})
_NAMESPACE_DICT_CALLS = frozenset(
    {
        "globals",
        "builtins.globals",
        "locals",
        "builtins.locals",
        "vars",
        "builtins.vars",
    }
)
_ATTRGETTER_TARGETS = frozenset({"operator.attrgetter"})
_SYS_MODULES_METHODS = frozenset({"sys.modules.get", "sys.modules.__getitem__"})


@dataclass(frozen=True)
class ModuleImport:
    rel_path: str
    function: str
    guarded_fqn: str
    lineno: int


@dataclass(frozen=True)
class SymbolRef:
    rel_path: str
    function: str
    ref: str
    lineno: int


def _module_fqn_for_relpath(rel_path: str) -> tuple[str, bool]:
    """Return ``(module_fqn, is_package_init)`` for a path relative to HARNESS_ROOT or SRC_ROOT."""
    parts = list(Path(rel_path).with_suffix("").parts)
    is_pkg = bool(parts and parts[-1] == "__init__")
    if is_pkg:
        parts = parts[:-1]
    if parts and parts[0] == "fi":
        return ".".join(parts), is_pkg
    fqn = ".".join([HARNESS_PKG, *parts]) if parts else HARNESS_PKG
    return fqn, is_pkg


def _resolve_from_module(
    current_fqn: str, is_pkg: bool, module: str | None, level: int
) -> str:
    if level == 0:
        return module or ""
    pkg_parts = current_fqn.split(".") if is_pkg else current_fqn.split(".")[:-1]
    up = level - 1
    if up > len(pkg_parts):
        return ""
    base = pkg_parts[: len(pkg_parts) - up]
    if module:
        return ".".join([*base, module])
    return ".".join(base)


def _canonicalize_fqn(fqn: str, module_exports: Mapping[str, Mapping[str, str]]) -> str:
    """Follow transitive module-level re-exports (e.g. ``authoring_runtime_validation.kit_adapt``)
    until a fixed point is reached."""
    if not module_exports or "." not in fqn:
        return fqn
    current = fqn
    seen: set[str] = {current}
    for _ in range(_MAX_REEXPORT_HOPS):
        rewritten: str | None = None
        parts = current.split(".")
        # Check longest matching `<module_fqn>.<attr>` prefix.
        for split_at in range(len(parts) - 1, 0, -1):
            mod_fqn = ".".join(parts[:split_at])
            attr = parts[split_at]
            exports = module_exports.get(mod_fqn)
            if exports and attr in exports:
                tail = parts[split_at + 1 :]
                rewritten = ".".join([exports[attr], *tail]) if tail else exports[attr]
                break
        if rewritten is None or rewritten in seen:
            return current
        seen.add(rewritten)
        current = rewritten
    return current


def _is_guarded_or_parent(fqn: str) -> bool:
    for guarded_fqn in _GUARDED_FQNS:
        if (
            fqn == guarded_fqn
            or fqn.startswith(guarded_fqn + ".")
            or guarded_fqn.startswith(fqn + ".")
        ):
            return True
    return False


def _strict_parent_guarded_children(fqn: str) -> list[tuple[str, str]]:
    """Return ``(guarded_fqn, short)`` pairs strictly nested below ``fqn``."""
    prefix = fqn + "."
    return [
        (guarded_fqn, short)
        for guarded_fqn, short in _GUARDED_FQNS.items()
        if guarded_fqn.startswith(prefix)
    ]


def _match_guarded_path(
    fqn: str, module_exports: Mapping[str, Mapping[str, str]] = ()
) -> tuple[str, str, str] | None:
    """If ``fqn`` (after expanding module re-exports) equals or descends into a guarded
    module, return ``(guarded_fqn, short, attr)``.

    ``attr`` is ``"*"`` when ``fqn`` refers to the guarded module object itself, or the
    first attribute name inside the guarded module otherwise.
    """
    if not fqn.startswith("fi.") and fqn != "fi":
        return None
    canonical = _canonicalize_fqn(fqn, module_exports) if module_exports else fqn
    for guarded_fqn, short in _GUARDED_FQNS.items():
        if canonical == guarded_fqn:
            return guarded_fqn, short, "*"
        prefix = guarded_fqn + "."
        if canonical.startswith(prefix):
            attr = canonical[len(prefix) :]
            return guarded_fqn, short, attr
    return None


def _is_runtime_file(rel_path: str) -> bool:
    return any(
        rel_path.startswith(entry) if entry.endswith("/") else rel_path == entry
        for entry in RUN_TIME_FILES
    )


def _eval_const_str(node: ast.AST) -> str | None:
    """Fold constant string literals and ``+`` concatenations of string literals."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _eval_const_str(node.left)
        right = _eval_const_str(node.right)
        if left is not None and right is not None:
            return left + right
    return None


def _attribute_chain(node: ast.AST) -> list[str] | None:
    parts: list[str] = []
    cur: ast.AST = node
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if isinstance(cur, ast.Name):
        parts.append(cur.id)
        parts.reverse()
        return parts
    return None


def _docstring_node_ids(tree: ast.AST) -> set[int]:
    """Return node ids of module/class/function docstring Constant nodes."""
    ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(
            node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
        ):
            if (
                node.body
                and isinstance(node.body[0], ast.Expr)
                and isinstance(node.body[0].value, ast.Constant)
                and isinstance(node.body[0].value.value, str)
            ):
                ids.add(id(node.body[0].value))
    return ids


def _iter_block_statements(stmts: list[ast.stmt]):
    """Yield statements in a block recursively through control flow, stopping at nested defs."""
    for stmt in stmts:
        yield stmt
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        for child_list_name in ("body", "orelse", "finalbody"):
            child_list = getattr(stmt, child_list_name, None)
            if isinstance(child_list, list):
                yield from _iter_block_statements(child_list)
        if isinstance(stmt, ast.Try):
            for handler in stmt.handlers:
                yield from _iter_block_statements(handler.body)
        if hasattr(ast, "TryStar") and isinstance(stmt, ast.TryStar):
            for handler in stmt.handlers:
                yield from _iter_block_statements(handler.body)
        if hasattr(ast, "Match") and isinstance(stmt, ast.Match):
            for case in stmt.cases:
                yield from _iter_block_statements(case.body)


def _extract_module_bindings(
    rel_path: str, tree: ast.Module
) -> tuple[str, dict[str, str], list[str]]:
    """Collect module-level import bindings (plus `global`-promoted imports) and star-import bases."""
    current_fqn, is_pkg = _module_fqn_for_relpath(rel_path)
    bindings: dict[str, str] = {}
    star_bases: list[str] = []

    for stmt in _iter_block_statements(tree.body):
        if isinstance(stmt, ast.Import):
            for alias in stmt.names:
                if alias.asname:
                    bindings[alias.asname] = alias.name
                else:
                    root = alias.name.split(".", 1)[0]
                    bindings[root] = root
        elif isinstance(stmt, ast.ImportFrom):
            base = _resolve_from_module(current_fqn, is_pkg, stmt.module, stmt.level)
            if not base:
                continue
            for alias in stmt.names:
                if alias.name == "*":
                    star_bases.append(base)
                    continue
                local_name = alias.asname or alias.name
                bindings[local_name] = f"{base}.{alias.name}"

    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            declared_globals: set[str] = set()
            for stmt in _iter_block_statements(node.body):
                if isinstance(stmt, ast.Global):
                    declared_globals.update(stmt.names)
            if not declared_globals:
                continue
            for stmt in _iter_block_statements(node.body):
                if isinstance(stmt, ast.Import):
                    for alias in stmt.names:
                        local_name = alias.asname or alias.name.split(".", 1)[0]
                        if local_name in declared_globals:
                            bindings[local_name] = (
                                alias.name if alias.asname else local_name
                            )
                elif isinstance(stmt, ast.ImportFrom):
                    base = _resolve_from_module(
                        current_fqn, is_pkg, stmt.module, stmt.level
                    )
                    if not base:
                        continue
                    for alias in stmt.names:
                        if alias.name == "*":
                            continue
                        local_name = alias.asname or alias.name
                        if local_name in declared_globals:
                            bindings[local_name] = f"{base}.{alias.name}"

    return current_fqn, bindings, star_bases


def _build_module_exports(
    parsed_files: list[tuple[str, ast.Module]],
) -> dict[str, dict[str, str]]:
    """Pass 1: build ``module_fqn -> {exported_name: target_fqn}`` across all scanned modules,
    expanding ``from X import *`` to fixed point."""
    exports: dict[str, dict[str, str]] = {}
    stars: dict[str, list[str]] = {}
    for rel_path, tree in parsed_files:
        mod_fqn, bindings, star_bases = _extract_module_bindings(rel_path, tree)
        exports[mod_fqn] = bindings
        if star_bases:
            stars[mod_fqn] = star_bases

    # Propagate star imports to fixed point so re-exports through `from X import *` resolve.
    changed = True
    while changed:
        changed = False
        for mod_fqn, base_list in stars.items():
            target_map = exports[mod_fqn]
            for base in base_list:
                for name, fqn in exports.get(base, {}).items():
                    if name not in target_map:
                        target_map[name] = fqn
                        changed = True

    # Prune to only exports that can reach a guarded module (directly or transitively),
    # keeping lookup O(1) while preserving every transitive re-export chain.
    relevant: dict[str, dict[str, str]] = {}
    changed = True
    while changed:
        changed = False
        for mod_fqn, bindings in exports.items():
            for name, target in bindings.items():
                if not target.startswith("fi.") and target != "fi":
                    continue
                canonical = _canonicalize_fqn(target, relevant)
                if _is_guarded_or_parent(canonical) or canonical in relevant:
                    mod_rel = relevant.setdefault(mod_fqn, {})
                    if mod_rel.get(name) != canonical:
                        mod_rel[name] = canonical
                        changed = True
    return relevant


class _GuardedAnalyzer(ast.NodeVisitor):
    """Pass 2: resolve all imports/aliases lexically (including late, global, and transitive
    module re-exports) and collect every guarded import and reference."""

    def __init__(
        self,
        rel_path: str,
        tree: ast.Module,
        module_exports: Mapping[str, Mapping[str, str]] = (),
    ) -> None:
        self.rel_path = rel_path
        self.current_fqn, self.is_pkg = _module_fqn_for_relpath(rel_path)
        self.current_pkg_fqn = (
            self.current_fqn
            if self.is_pkg
            else self.current_fqn.rsplit(".", 1)[0]
            if "." in self.current_fqn
            else self.current_fqn
        )
        self._module_exports = module_exports
        self.imports: list[ModuleImport] = []
        self.refs: list[SymbolRef] = []
        _, mod_bindings, _ = _extract_module_bindings(rel_path, tree)
        self._scopes: list[tuple[str, dict[str, str], set[str]]] = [
            ("<module>", dict(mod_bindings), set())
        ]
        self._in_attribute_base: set[int] = set()
        self._docstring_ids = _docstring_node_ids(tree)

    @property
    def _func(self) -> str:
        return self._scopes[-1][0]

    def _qualify_child(self, name: str) -> str:
        parent = self._func
        if parent == "<module>":
            return name
        return f"{parent}.{name}"

    def _lookup(self, name: str) -> str | None:
        for _, bindings, _ in reversed(self._scopes):
            if name in bindings:
                return bindings[name]
        return None

    def _push_scope(self, qualified_name: str, body: list[ast.stmt]) -> None:
        declared_globals: set[str] = set()
        for stmt in _iter_block_statements(body):
            if isinstance(stmt, ast.Global):
                declared_globals.update(stmt.names)
        self._scopes.append((qualified_name, {}, declared_globals))

    def _pop_scope(self) -> None:
        self._scopes.pop()

    def _bind_name(self, local_name: str, fqn: str) -> None:
        _, bindings, declared_globals = self._scopes[-1]
        if local_name in declared_globals:
            self._scopes[0][1][local_name] = fqn
        else:
            bindings[local_name] = fqn

    def _resolve_chain(self, chain: list[str]) -> str | None:
        head_fqn = self._lookup(chain[0])
        if head_fqn is None:
            return None
        if len(chain) == 1:
            return head_fqn
        return ".".join([head_fqn, *chain[1:]])

    def _match(self, fqn: str) -> tuple[str, str, str] | None:
        return _match_guarded_path(fqn, self._module_exports)

    def _dynamic_import_target(
        self, node: ast.Call
    ) -> tuple[str | None, list[str], ast.AST | None] | None:
        chain = _attribute_chain(node.func)
        if chain is None:
            return None
        resolved_fn = self._resolve_chain(chain)
        is_dynamic = resolved_fn in _DYNAMIC_IMPORT_TARGETS or chain in (
            ["__import__"],
            ["importlib", "import_module"],
        )
        if not is_dynamic or not node.args:
            return None

        target: str | None = None
        arg0 = node.args[0]
        if isinstance(arg0, ast.Constant) and isinstance(arg0.value, str):
            raw_target = arg0.value
            target = raw_target
            if raw_target.startswith("."):
                level = len(raw_target) - len(raw_target.lstrip("."))
                rest = raw_target[level:] or None
                pkg_arg: str | None = None
                if (
                    len(node.args) >= 2
                    and isinstance(node.args[1], ast.Constant)
                    and isinstance(node.args[1].value, str)
                ):
                    pkg_arg = node.args[1].value
                for kw in node.keywords:
                    if (
                        kw.arg == "package"
                        and isinstance(kw.value, ast.Constant)
                        and isinstance(kw.value.value, str)
                    ):
                        pkg_arg = kw.value.value
                base_fqn = pkg_arg or self.current_fqn
                base_is_pkg = pkg_arg is not None or self.is_pkg
                target = _resolve_from_module(base_fqn, base_is_pkg, rest, level)
        elif isinstance(arg0, ast.Name) and arg0.id == "__package__":
            target = self.current_pkg_fqn
        elif isinstance(arg0, ast.Name) and arg0.id == "__name__":
            target = self.current_fqn

        fromlist: list[str] = []
        fromlist_node: ast.AST | None = None
        if len(node.args) >= 4:
            fromlist_node = node.args[3]
        for kw in node.keywords:
            if kw.arg == "fromlist":
                fromlist_node = kw.value
        if isinstance(fromlist_node, (ast.List, ast.Tuple, ast.Set)):
            for elt in fromlist_node.elts:
                if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                    fromlist.append(elt.value)
        return target, fromlist, fromlist_node

    def _resolve_expr_fqn(self, node: ast.AST) -> str | None:
        chain = _attribute_chain(node)
        if chain is not None:
            return self._resolve_chain(chain)
        if isinstance(node, ast.Subscript):
            val_chain = _attribute_chain(node.value)
            if val_chain is not None:
                resolved_val = self._resolve_chain(val_chain) or ".".join(val_chain)
                if resolved_val == "sys.modules":
                    if isinstance(node.slice, ast.Name):
                        if node.slice.id == "__package__":
                            return self.current_pkg_fqn
                        if node.slice.id == "__name__":
                            return self.current_fqn
                    if isinstance(node.slice, ast.Constant) and isinstance(
                        node.slice.value, str
                    ):
                        return node.slice.value
        if isinstance(node, ast.Call):
            dyn = self._dynamic_import_target(node)
            if dyn is not None and dyn[0] is not None:
                return dyn[0]
            fn_chain = _attribute_chain(node.func)
            if fn_chain is not None:
                resolved_fn = self._resolve_chain(fn_chain) or ".".join(fn_chain)
                if resolved_fn in _SYS_MODULES_METHODS and node.args:
                    arg0 = node.args[0]
                    if isinstance(arg0, ast.Name):
                        if arg0.id == "__package__":
                            return self.current_pkg_fqn
                        if arg0.id == "__name__":
                            return self.current_fqn
                    if isinstance(arg0, ast.Constant) and isinstance(arg0.value, str):
                        return arg0.value
        if isinstance(node, ast.Attribute):
            base = self._resolve_expr_fqn(node.value)
            if base is not None:
                return f"{base}.{node.attr}"
        return None

    def _record_guarded_ref(
        self, guarded_fqn: str, short: str, attr: str, lineno: int
    ) -> None:
        self.imports.append(
            ModuleImport(self.rel_path, self._func, guarded_fqn, lineno)
        )
        self.refs.append(
            SymbolRef(self.rel_path, self._func, f"{short}.{attr}", lineno)
        )

    def _record_parent_alias(self, fqn: str, lineno: int) -> bool:
        if not fqn.startswith("fi.") and fqn != "fi":
            return False
        canonical = _canonicalize_fqn(fqn, self._module_exports)
        children = _strict_parent_guarded_children(canonical)
        if not children:
            return False
        for guarded_fqn, short in children:
            self._record_guarded_ref(guarded_fqn, short, "__parent_alias__", lineno)
        return True

    def _resolve_bindable_fqn(self, value: ast.AST) -> str | None:
        val_fqn = self._resolve_expr_fqn(value)
        if val_fqn is None or (not val_fqn.startswith("fi.") and val_fqn != "fi"):
            return None
        canonical = _canonicalize_fqn(val_fqn, self._module_exports)
        if _is_guarded_or_parent(canonical) or canonical in self._module_exports:
            return canonical
        return None

    def _bind_target_expr(self, target: ast.AST, value: ast.AST) -> None:
        if isinstance(target, ast.Name):
            bindable = self._resolve_bindable_fqn(value)
            if bindable is not None:
                self._bind_name(target.id, bindable)
            return
        if (
            isinstance(target, (ast.Tuple, ast.List))
            and isinstance(value, (ast.Tuple, ast.List))
            and len(target.elts) == len(value.elts)
        ):
            for sub_target, sub_value in zip(target.elts, value.elts, strict=True):
                self._bind_target_expr(sub_target, sub_value)

    def _default_arg_bindings(self, args: ast.arguments) -> list[tuple[str, str]]:
        bound: list[tuple[str, str]] = []
        pos_args = [*args.posonlyargs, *args.args]
        if args.defaults:
            for arg, default in zip(
                pos_args[-len(args.defaults) :], args.defaults, strict=True
            ):
                bindable = self._resolve_bindable_fqn(default)
                if bindable is not None:
                    bound.append((arg.arg, bindable))
        for arg, default in zip(args.kwonlyargs, args.kw_defaults, strict=True):
            if default is None:
                continue
            bindable = self._resolve_bindable_fqn(default)
            if bindable is not None:
                bound.append((arg.arg, bindable))
        return bound

    def _visit_signature_annotations(
        self, node: ast.FunctionDef | ast.AsyncFunctionDef
    ) -> None:
        all_args = [
            *node.args.posonlyargs,
            *node.args.args,
            *node.args.kwonlyargs,
        ]
        if node.args.vararg is not None:
            all_args.append(node.args.vararg)
        if node.args.kwarg is not None:
            all_args.append(node.args.kwarg)
        for arg in all_args:
            if arg.annotation is not None:
                self.visit(arg.annotation)
        if node.returns is not None:
            self.visit(node.returns)

    def _scan_expr_for_guarded_segments(
        self, expr: ast.AST, lineno: int, tag: str
    ) -> None:
        """Detect computed dynamic-import or sys.modules key expressions containing a guarded segment."""
        folded = _eval_const_str(expr)
        if folded is not None:
            matched = self._match(folded)
            if matched is not None:
                guarded_fqn, short, _ = matched
                self._record_guarded_ref(guarded_fqn, short, tag, lineno)
                return
            m = _GUARDED_SEGMENT_RE.search(folded)
            if m is not None:
                matched_seg = m.group(0).strip(".")
                short = matched_seg.rsplit(".", 1)[-1]
                for guarded_fqn, candidate_short in _GUARDED_FQNS.items():
                    if candidate_short == short:
                        self._record_guarded_ref(guarded_fqn, short, tag, lineno)
                        return
            self._record_parent_alias(folded.rstrip("."), lineno)
            return
        for sub in ast.walk(expr):
            if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
                m = _GUARDED_SEGMENT_RE.search(sub.value)
                if m is not None:
                    matched_seg = m.group(0).strip(".")
                    short = matched_seg.rsplit(".", 1)[-1]
                    for guarded_fqn, candidate_short in _GUARDED_FQNS.items():
                        if candidate_short == short:
                            self._record_guarded_ref(guarded_fqn, short, tag, lineno)
                            break
                else:
                    stripped = sub.value.rstrip(".")
                    if stripped in (HARNESS_PKG, f"{HARNESS_PKG}.source_schema"):
                        self._record_parent_alias(stripped, lineno)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        for decorator in node.decorator_list:
            self.visit(decorator)
        self._visit_signature_annotations(node)
        default_bindings = self._default_arg_bindings(node.args)
        for default in (*node.args.defaults, *node.args.kw_defaults):
            if default is not None:
                self.visit(default)
        self._push_scope(self._qualify_child(node.name), node.body)
        for arg_name, fqn in default_bindings:
            self._bind_name(arg_name, fqn)
        for stmt in node.body:
            self.visit(stmt)
        self._pop_scope()

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        for decorator in node.decorator_list:
            self.visit(decorator)
        self._visit_signature_annotations(node)
        default_bindings = self._default_arg_bindings(node.args)
        for default in (*node.args.defaults, *node.args.kw_defaults):
            if default is not None:
                self.visit(default)
        self._push_scope(self._qualify_child(node.name), node.body)
        for arg_name, fqn in default_bindings:
            self._bind_name(arg_name, fqn)
        for stmt in node.body:
            self.visit(stmt)
        self._pop_scope()

    def visit_Lambda(self, node: ast.Lambda) -> None:
        default_bindings = self._default_arg_bindings(node.args)
        for default in (*node.args.defaults, *node.args.kw_defaults):
            if default is not None:
                self.visit(default)
        self._push_scope(self._qualify_child("<lambda>"), [])
        for arg_name, fqn in default_bindings:
            self._bind_name(arg_name, fqn)
        self.visit(node.body)
        self._pop_scope()

    def visit_GeneratorExp(self, node: ast.GeneratorExp) -> None:
        self._push_scope(self._qualify_child("<genexpr>"), [])
        self.generic_visit(node)
        self._pop_scope()

    def visit_ListComp(self, node: ast.ListComp) -> None:
        self._push_scope(self._qualify_child("<listcomp>"), [])
        self.generic_visit(node)
        self._pop_scope()

    def visit_SetComp(self, node: ast.SetComp) -> None:
        self._push_scope(self._qualify_child("<setcomp>"), [])
        self.generic_visit(node)
        self._pop_scope()

    def visit_DictComp(self, node: ast.DictComp) -> None:
        self._push_scope(self._qualify_child("<dictcomp>"), [])
        self.generic_visit(node)
        self._pop_scope()

    def visit_Assign(self, node: ast.Assign) -> None:
        for target in node.targets:
            self._bind_target_expr(target, node.value)
        self.generic_visit(node)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        if node.value is not None:
            self._bind_target_expr(node.target, node.value)
        self.generic_visit(node)

    def visit_NamedExpr(self, node: ast.NamedExpr) -> None:
        self._bind_target_expr(node.target, node.value)
        self.generic_visit(node)

    def visit_With(self, node: ast.With) -> None:
        for item in node.items:
            if item.optional_vars is not None:
                self._bind_target_expr(item.optional_vars, item.context_expr)
        self.generic_visit(node)

    def visit_AsyncWith(self, node: ast.AsyncWith) -> None:
        for item in node.items:
            if item.optional_vars is not None:
                self._bind_target_expr(item.optional_vars, item.context_expr)
        self.generic_visit(node)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        for decorator in node.decorator_list:
            self.visit(decorator)
        for base in node.bases:
            self.visit(base)
        for kw in node.keywords:
            self.visit(kw)
        self._push_scope(self._qualify_child(node.name), node.body)
        for stmt in node.body:
            self.visit(stmt)
        self._pop_scope()

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            target = alias.name
            if alias.asname:
                self._bind_name(alias.asname, target)
            else:
                root = target.split(".", 1)[0]
                self._bind_name(root, root)
            matched = self._match(target)
            if matched is not None:
                guarded_fqn, _, _ = matched
                self.imports.append(
                    ModuleImport(self.rel_path, self._func, guarded_fqn, node.lineno)
                )

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        base = _resolve_from_module(
            self.current_fqn, self.is_pkg, node.module, node.level
        )
        if not base:
            return
        for alias in node.names:
            if alias.name == "*":
                matched = self._match(base)
                if matched is not None:
                    guarded_fqn, short, _ = matched
                    self._record_guarded_ref(guarded_fqn, short, "*", node.lineno)
                else:
                    self._record_parent_alias(base, node.lineno)
                # Also check if `base` re-exports any guarded module or symbol.
                for exported_name, target_fqn in self._module_exports.get(
                    base, {}
                ).items():
                    self._bind_name(exported_name, target_fqn)
                    exp_match = self._match(target_fqn)
                    if exp_match is not None:
                        guarded_fqn, short, attr = exp_match
                        self._record_guarded_ref(guarded_fqn, short, attr, node.lineno)
                continue

            full_target = f"{base}.{alias.name}"
            local_name = alias.asname or alias.name
            self._bind_name(local_name, full_target)

            matched = self._match(full_target)
            if matched is not None:
                guarded_fqn, short, attr = matched
                self.imports.append(
                    ModuleImport(self.rel_path, self._func, guarded_fqn, node.lineno)
                )
                if attr != "*":
                    self.refs.append(
                        SymbolRef(
                            self.rel_path, self._func, f"{short}.{attr}", node.lineno
                        )
                    )

    def visit_Call(self, node: ast.Call) -> None:
        chain = _attribute_chain(node.func)
        resolved_fn = (
            (self._resolve_chain(chain) or ".".join(chain))
            if chain is not None
            else None
        )
        is_dynamic_call = resolved_fn in _DYNAMIC_IMPORT_TARGETS or chain in (
            ["__import__"],
            ["importlib", "import_module"],
        )
        dyn = self._dynamic_import_target(node)
        if dyn is not None:
            target, fromlist, fromlist_node = dyn
            if target is not None:
                matched = self._match(target)
                if matched is not None:
                    guarded_fqn, short, _ = matched
                    self._record_guarded_ref(
                        guarded_fqn, short, "__dynamic__", node.lineno
                    )
                for name in fromlist:
                    item_matched = self._match(f"{target}.{name}")
                    if item_matched is not None:
                        guarded_fqn, short, attr = item_matched
                        self._record_guarded_ref(
                            guarded_fqn,
                            short,
                            "__dynamic__" if attr == "*" else attr,
                            node.lineno,
                        )
            else:
                self._scan_expr_for_guarded_segments(
                    node.args[0], node.lineno, "__dynamic__"
                )
            if fromlist_node is not None:
                self._scan_expr_for_guarded_segments(
                    fromlist_node, node.lineno, "__dynamic__"
                )
        elif is_dynamic_call and node.args:
            self._scan_expr_for_guarded_segments(
                node.args[0], node.lineno, "__dynamic__"
            )

        if chain is not None:
            if resolved_fn in _GETATTR_TARGETS and len(node.args) >= 2:
                base_fqn = self._resolve_expr_fqn(node.args[0])
                if base_fqn is not None:
                    attr_const = _eval_const_str(node.args[1])
                    if attr_const is not None:
                        matched = self._match(f"{base_fqn}.{attr_const}")
                        if matched is not None:
                            guarded_fqn, short, attr = matched
                            self._record_guarded_ref(
                                guarded_fqn, short, attr, node.lineno
                            )
                    else:
                        canonical_base = _canonicalize_fqn(
                            base_fqn, self._module_exports
                        )
                        if (
                            _is_guarded_or_parent(canonical_base)
                            or canonical_base in self._module_exports
                        ):
                            self._record_guarded_ref(
                                canonical_base,
                                canonical_base.rsplit(".", 1)[-1],
                                "__dynamic_getattr__",
                                node.lineno,
                            )

            if resolved_fn in _VARS_TARGETS and node.args:
                base_fqn = self._resolve_expr_fqn(node.args[0])
                if base_fqn is not None:
                    canonical_base = _canonicalize_fqn(base_fqn, self._module_exports)
                    if (
                        _is_guarded_or_parent(canonical_base)
                        or canonical_base in self._module_exports
                    ):
                        self._record_guarded_ref(
                            canonical_base,
                            canonical_base.rsplit(".", 1)[-1],
                            "__vars__",
                            node.lineno,
                        )

            if resolved_fn in _SYS_MODULES_METHODS and node.args:
                self._scan_expr_for_guarded_segments(
                    node.args[0], node.lineno, "__dynamic__"
                )

            if resolved_fn in _ATTRGETTER_TARGETS:
                for arg in node.args:
                    self._scan_expr_for_guarded_segments(
                        arg, node.lineno, "__attrgetter__"
                    )

        self.generic_visit(node)

    def visit_Subscript(self, node: ast.Subscript) -> None:
        val_chain = _attribute_chain(node.value)
        if val_chain is not None:
            resolved_val = self._resolve_chain(val_chain) or ".".join(val_chain)
            if resolved_val == "sys.modules":
                self._scan_expr_for_guarded_segments(
                    node.slice, node.lineno, "__dynamic__"
                )
        elif isinstance(node.value, ast.Call) and not node.value.args:
            fn_chain = _attribute_chain(node.value.func)
            if fn_chain is not None:
                resolved_fn = self._resolve_chain(fn_chain) or ".".join(fn_chain)
                if resolved_fn in _NAMESPACE_DICT_CALLS:
                    self._scan_expr_for_guarded_segments(
                        node.slice, node.lineno, "__namespace__"
                    )
        self.generic_visit(node)

    def _mark_chain_nodes(self, node: ast.Attribute) -> None:
        cur: ast.AST = node.value
        while isinstance(cur, ast.Attribute):
            self._in_attribute_base.add(id(cur))
            cur = cur.value
        if isinstance(cur, ast.Name):
            self._in_attribute_base.add(id(cur))

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if id(node) in self._in_attribute_base:
            return
        if node.attr in _UNIQUE_GUARDED_NAMES:
            guarded_fqn = f"{HARNESS_PKG}.{node.attr}"
            self._record_guarded_ref(guarded_fqn, node.attr, "*", node.lineno)
        if node.attr == "__dict__":
            base_fqn = self._resolve_expr_fqn(node.value)
            if base_fqn is not None:
                canonical_base = _canonicalize_fqn(base_fqn, self._module_exports)
                if (
                    _is_guarded_or_parent(canonical_base)
                    or canonical_base in self._module_exports
                ):
                    self._record_guarded_ref(
                        canonical_base,
                        canonical_base.rsplit(".", 1)[-1],
                        "__dict__",
                        node.lineno,
                    )
                    self._mark_chain_nodes(node)
                    return
        resolved = self._resolve_expr_fqn(node)
        if resolved is not None:
            matched = self._match(resolved)
            if matched is not None:
                guarded_fqn, short, attr = matched
                self._record_guarded_ref(guarded_fqn, short, attr, node.lineno)
                self._mark_chain_nodes(node)
                return
            if self._record_parent_alias(resolved, node.lineno):
                self._mark_chain_nodes(node)
                return
        # Walk intermediate attributes before marking the chain visited so an unresolvable
        # root (e.g. parameter `mod.kit_adapt.adapt` or `self.kit_adapt.adapt`) cannot hide
        # an inner guarded segment.
        cur: ast.AST = node.value
        while isinstance(cur, ast.Attribute):
            if cur.attr in _UNIQUE_GUARDED_NAMES:
                guarded_fqn = f"{HARNESS_PKG}.{cur.attr}"
                self._record_guarded_ref(guarded_fqn, cur.attr, "*", cur.lineno)
            cur = cur.value
        if _attribute_chain(node) is not None:
            self._mark_chain_nodes(node)
        self.generic_visit(node)

    def visit_Name(self, node: ast.Name) -> None:
        if id(node) in self._in_attribute_base:
            return
        if not isinstance(node.ctx, ast.Load):
            return
        resolved = self._lookup(node.id)
        if resolved is None:
            return
        matched = self._match(resolved)
        if matched is not None:
            guarded_fqn, short, attr = matched
            self._record_guarded_ref(guarded_fqn, short, attr, node.lineno)
            return
        self._record_parent_alias(resolved, node.lineno)

    def visit_Constant(self, node: ast.Constant) -> None:
        if id(node) in self._docstring_ids:
            return
        if not isinstance(node.value, str):
            return
        # features.py declares string feature names (e.g. "install_ladder" in ALK-5);
        # real imports/attribute accesses in features.py are still checked normally.
        if self.rel_path == "features.py":
            return
        value = node.value
        if value in _UNIQUE_GUARDED_NAMES:
            guarded_fqn = f"{HARNESS_PKG}.{value}"
            self._record_guarded_ref(guarded_fqn, value, "__literal__", node.lineno)
            return
        if value in _GUARDED_FILENAMES:
            guarded_fqn, short = _GUARDED_FILENAMES[value]
            self._record_guarded_ref(guarded_fqn, short, "__literal__", node.lineno)
            return
        if "." in value and (
            value.startswith("fi.")
            or any(short in value for short in _GUARDED_SHORT_NAMES)
        ):
            matched = self._match(value)
            if matched is not None:
                guarded_fqn, short, _ = matched
                self._record_guarded_ref(guarded_fqn, short, "__literal__", node.lineno)
                return
        if (
            _RELATIVE_GUARDED_LITERAL_RE.match(value)
            or "fi.alk.harness" in value
            or _IMPORT_GUARDED_LITERAL_RE.search(value)
        ):
            m = _GUARDED_SEGMENT_RE.search(value)
            if m is not None:
                matched_seg = m.group(0).strip(".")
                short = matched_seg.rsplit(".", 1)[-1]
                for guarded_fqn, candidate_short in _GUARDED_FQNS.items():
                    if candidate_short == short:
                        self._record_guarded_ref(
                            guarded_fqn, short, "__literal__", node.lineno
                        )
                        break


def _analyze_sources(
    sources: Mapping[str, str],
) -> tuple[list[ModuleImport], list[SymbolRef]]:
    parsed = [
        (rel_path, ast.parse(text, filename=rel_path))
        for rel_path, text in sources.items()
    ]
    module_exports = _build_module_exports(parsed)
    all_imports: list[ModuleImport] = []
    all_refs: list[SymbolRef] = []
    for rel_path, tree in parsed:
        analyzer = _GuardedAnalyzer(rel_path, tree, module_exports=module_exports)
        analyzer.visit(tree)
        all_imports.extend(analyzer.imports)
        all_refs.extend(analyzer.refs)
    return all_imports, all_refs


def _analyze_source(
    rel_path: str, source_text: str
) -> tuple[list[ModuleImport], list[SymbolRef]]:
    return _analyze_sources({rel_path: source_text})


@functools.lru_cache(maxsize=1)
def _collect_usage() -> tuple[tuple[ModuleImport, ...], tuple[SymbolRef, ...]]:
    sources: dict[str, str] = {}
    for path in sorted(FI_ROOT.rglob("*.py")):
        if path.is_relative_to(HARNESS_ROOT):
            rel_path = path.relative_to(HARNESS_ROOT).as_posix()
        else:
            rel_path = path.relative_to(SRC_ROOT).as_posix()
        sources[rel_path] = path.read_text(encoding="utf-8")
    imports, refs = _analyze_sources(sources)
    return tuple(imports), tuple(refs)


def _is_guarded_module_file(rel_path: str) -> bool:
    fqn, _ = _module_fqn_for_relpath(rel_path)
    return _match_guarded_path(fqn) is not None


def _check_allowlist(refs: Sequence[SymbolRef]) -> list[str]:
    violations: list[str] = []
    for item in refs:
        if _is_guarded_module_file(item.rel_path):
            continue
        allowed = ALLOWED.get((item.rel_path, item.function), frozenset())
        if item.ref not in allowed:
            violations.append(
                f"{item.rel_path}:{item.lineno} ({item.function}) references {item.ref}"
            )
    return violations


def _check_bundle_author_refs(refs: Sequence[SymbolRef]) -> list[str]:
    return [
        f"bundle_author_v2.py:{item.lineno} ({item.function}) forbidden ref {item.ref}"
        for item in refs
        if item.rel_path == "bundle_author_v2.py"
        and item.ref not in _BUNDLE_AUTHOR_ALLOWED_REFS
    ]


def _check_allowed_import_files(imports: Sequence[ModuleImport]) -> list[str]:
    allowed_files = {rel_path for rel_path, _ in ALLOWED}
    violations: list[str] = []
    for item in imports:
        if _is_guarded_module_file(item.rel_path):
            continue
        if item.rel_path not in allowed_files:
            violations.append(
                f"{item.rel_path}:{item.lineno} ({item.function}) imports {item.guarded_fqn}"
            )
    return violations


def test_every_guarded_reference_is_in_allowlist() -> None:
    _, refs = _collect_usage()
    violations = _check_allowlist(refs)
    assert not violations, "Disallowed guarded module references:\n" + "\n".join(
        violations
    )


def test_guarded_imports_only_in_allowed_files() -> None:
    imports, _ = _collect_usage()
    violations = _check_allowed_import_files(imports)
    assert not violations, (
        "Guarded modules may only be imported in ALLOWED files:\n"
        + "\n".join(violations)
    )


def test_runtime_files_never_import_guarded_modules() -> None:
    imports, _ = _collect_usage()
    violations = [
        f"{item.rel_path}:{item.lineno} ({item.function}) imports {item.guarded_fqn}"
        for item in imports
        if _is_runtime_file(item.rel_path)
    ]
    assert not violations, (
        "Runtime files must never import guarded modules:\n" + "\n".join(violations)
    )


def test_bundle_author_v2_is_exec_free_for_guarded_modules() -> None:
    _, refs = _collect_usage()
    violations = _check_bundle_author_refs(refs)
    assert not violations, (
        "bundle_author_v2.py must not reference execution entrypoints:\n"
        + "\n".join(violations)
    )


def test_allowlist_entries_are_observed_in_codebase() -> None:
    """Positive control: every (file, fn, ref) in ALLOWED must actually be observed in
    scanned sources, proving FI_ROOT was scanned and no ALLOWED entry is stale."""
    _, refs = _collect_usage()
    observed = {(item.rel_path, item.function, item.ref) for item in refs}
    assert observed, "expected at least one guarded reference in scanned sources"
    missing = [
        f"{rel_path} ({fn}) -> {ref}"
        for (rel_path, fn), allowed_refs in ALLOWED.items()
        for ref in sorted(allowed_refs)
        if (rel_path, fn, ref) not in observed
    ]
    assert not missing, (
        "Stale ALLOWED entries not observed in scanned sources:\n" + "\n".join(missing)
    )


_SMUGGLED_SINGLE_FILE_CASES: tuple[tuple[str, str, str, str | None], ...] = (
    (
        "aliased_from_import",
        "some_module.py",
        "from . import kit_adapt as ka\ndef sneaky():\n    return ka.adapt(None)\n",
        "kit_adapt.adapt",
    ),
    (
        "direct_from_import_alias",
        "some_module.py",
        "def sneaky():\n"
        "    from fi.alk.harness.source_schema.live import capture as cap\n"
        "    return cap()\n",
        "live.capture",
    ),
    (
        "getattr_disallowed_symbol_in_allowed_fn",
        "authoring_runtime_validation.py",
        "from . import kit_adapt\n"
        "def _validate_and_repair():\n"
        "    return getattr(kit_adapt, 'LEDGER')\n",
        "kit_adapt.LEDGER",
    ),
    (
        "getattr_parent_package_in_runtime_file",
        "call_runner.py",
        "from fi.alk import harness\n"
        "def sneak():\n"
        "    return getattr(harness, 'kit_adapt')\n",
        "kit_adapt.*",
    ),
    (
        "parent_pkg_relative_source_schema",
        "call_runner.py",
        "from . import source_schema\n"
        "def sneak():\n"
        "    return source_schema.live.capture()\n",
        "live.capture",
    ),
    (
        "parent_pkg_absolute_source_schema",
        "hosted_entrypoint.py",
        "import fi.alk.harness.source_schema\n"
        "def sneak():\n"
        "    return fi.alk.harness.source_schema.live.capture()\n",
        "live.capture",
    ),
    (
        "parent_pkg_aliased_harness",
        "some_module.py",
        "import fi.alk.harness as h\n"
        "def sneak():\n"
        "    return h.kit_adapt.adapt(None)\n",
        "kit_adapt.adapt",
    ),
    (
        "parent_pkg_world_runtime",
        "world/runtime.py",
        "from fi.alk import harness\n"
        "def sneak():\n"
        "    return harness.kit_adapt.ADAPTERS\n",
        "kit_adapt.ADAPTERS",
    ),
    (
        "late_module_import_e402",
        "some_module.py",
        "def sneaky(ctx):\n    return kit_adapt.adapt(ctx)\nfrom . import kit_adapt\n",
        "kit_adapt.adapt",
    ),
    (
        "global_import_in_other_fn",
        "some_module.py",
        "def loader():\n"
        "    global ka\n"
        "    from . import kit_adapt as ka\n"
        "def user(ctx):\n"
        "    return ka.adapt(ctx)\n",
        "some_module.py:5 (user) references kit_adapt.adapt",
    ),
    (
        "nested_method_shadowing_allowed_name",
        "authoring_runtime_validation.py",
        "from . import kit_adapt\n"
        "class Fake:\n"
        "    def _validate_and_repair(self):\n"
        "        return kit_adapt.adapt(None)\n",
        "Fake._validate_and_repair",
    ),
    (
        "lambda_inside_allowed_fn",
        "authoring_runtime_validation.py",
        "from . import kit_adapt\n"
        "def _validate_and_repair():\n"
        "    return lambda ctx: kit_adapt.adapt(ctx)\n",
        "_validate_and_repair.<lambda>",
    ),
    (
        "listcomp_inside_allowed_fn",
        "authoring_runtime_validation.py",
        "from . import kit_adapt\n"
        "def _validate_and_repair(ctxs):\n"
        "    return [kit_adapt.adapt(c) for c in ctxs]\n",
        "_validate_and_repair.<listcomp>",
    ),
    (
        "star_import_of_parent_package",
        "call_runner.py",
        "from fi.alk.harness import *\n",
        "__parent_alias__",
    ),
    (
        "unresolvable_param_chain_kit_adapt",
        "call_runner.py",
        "def _hook(mod, ctx):\n    return mod.kit_adapt.adapt(ctx)\n",
        "kit_adapt.*",
    ),
    (
        "unresolvable_self_chain_kit_adapt",
        "call_runner.py",
        "class C:\n    def run(self, ctx):\n        return self.kit_adapt.adapt(ctx)\n",
        "kit_adapt.*",
    ),
    (
        "importlib_relative_alias",
        "call_runner.py",
        "from importlib import import_module as im\n"
        "def sneak():\n"
        "    return im('.kit_adapt', package='fi.alk.harness')\n",
        None,
    ),
    (
        "dunder_import_fromlist",
        "call_runner.py",
        "def sneak():\n"
        "    return __import__('fi.alk.harness', fromlist=['kit_adapt'])\n",
        None,
    ),
    (
        "importlib_parent_attr",
        "call_runner.py",
        "import importlib\n"
        "def sneak():\n"
        "    return importlib.import_module('fi.alk.harness').kit_adapt\n",
        None,
    ),
    (
        "sys_modules_literal",
        "call_runner.py",
        "import sys\n"
        "def sneak():\n"
        "    return sys.modules['fi.alk.harness.kit_adapt']\n",
        None,
    ),
    (
        "importlib_fstring_package",
        "call_runner.py",
        "import importlib\n"
        "def sneak():\n"
        "    return importlib.import_module(f'{__package__}.kit_adapt')\n",
        None,
    ),
    (
        "importlib_computed_harness_prefix",
        "call_runner.py",
        "import importlib\n"
        "def sneak(name):\n"
        "    return importlib.import_module('fi.alk.harness.' + name)\n",
        None,
    ),
    (
        "sys_modules_computed_name",
        "call_runner.py",
        "import sys\n"
        "def sneak():\n"
        "    return sys.modules[__name__.rsplit('.', 1)[0] + '.kit_adapt']\n",
        None,
    ),
    (
        "deep_attr_on_allowed_symbol",
        "authoring_runtime_validation.py",
        "from . import kit_adapt\n"
        "def _validate_and_repair():\n"
        "    return kit_adapt.adapt.__globals__['ADAPTERS']\n",
        "kit_adapt.adapt.__globals__",
    ),
    (
        "function_annotations_guarded_types",
        "some_module.py",
        "from . import kit_adapt\n"
        "def annotated(x: kit_adapt.AdaptContext) -> kit_adapt.Adapted:\n"
        "    return x\n",
        "kit_adapt.Adapted",
    ),
    (
        "vars_on_parent_package",
        "call_runner.py",
        "from fi.alk import harness\n"
        "def sneak():\n"
        "    return vars(harness)['kit_adapt']\n",
        None,
    ),
    (
        "dunder_dict_on_parent_package",
        "call_runner.py",
        "from fi.alk import harness\n"
        "def sneak():\n"
        "    return harness.__dict__['kit_adapt']\n",
        None,
    ),
    (
        "getattr_concat_string_on_parent",
        "call_runner.py",
        "from fi.alk import harness\n"
        "def sneak():\n"
        "    return getattr(harness, 'kit_' + 'adapt')\n",
        None,
    ),
    (
        "sys_modules_get_computed",
        "call_runner.py",
        "import sys\n"
        "def sneak():\n"
        "    return sys.modules.get(__package__ + '.kit_adapt')\n",
        None,
    ),
    (
        "operator_attrgetter",
        "call_runner.py",
        "import operator\n"
        "from fi.alk import harness\n"
        "def sneak():\n"
        "    return operator.attrgetter('kit_adapt.adapt')(harness)\n",
        None,
    ),
    (
        "exec_guarded_import_string",
        "call_runner.py",
        "def sneak():\n    exec('from fi.alk.harness import kit_adapt')\n",
        None,
    ),
    (
        "globals_subscript",
        "some_module.py",
        "from . import kit_adapt\ndef sneak():\n    return globals()['kit_adapt']\n",
        None,
    ),
    (
        "importlib_dunder_package",
        "call_runner.py",
        "import importlib\n"
        "def sneak(ctx):\n"
        "    return importlib.import_module(__package__).kit_adapt.adapt(ctx)\n",
        None,
    ),
    (
        "dunder_import_dunder_package",
        "call_runner.py",
        "def sneak():\n"
        "    return __import__(__package__, fromlist=['kit_adapt']).kit_adapt\n",
        None,
    ),
    (
        "getattr_sys_modules_dunder_package",
        "call_runner.py",
        "import sys\n"
        "def sneak(name):\n"
        "    return getattr(sys.modules[__package__], name)\n",
        None,
    ),
    (
        "runpy_kit_adapt_py",
        "call_runner.py",
        "import runpy\n"
        "from pathlib import Path\n"
        "def sneak():\n"
        "    return runpy.run_path(Path(__file__).with_name('kit_adapt.py'))\n",
        None,
    ),
    (
        "runpy_observe_py",
        "call_runner.py",
        "import runpy\n"
        "from pathlib import Path\n"
        "def sneak():\n"
        "    return runpy.run_path(Path(__file__).with_name('observe.py'))\n",
        "observe.__literal__",
    ),
    (
        "runpy_live_py",
        "call_runner.py",
        "import runpy\n"
        "from pathlib import Path\n"
        "def sneak():\n"
        "    return runpy.run_path(Path(__file__).with_name('live.py'))\n",
        "live.__literal__",
    ),
    (
        "assign_parent_source_schema",
        "some_module.py",
        "from . import source_schema\n"
        "def sneak():\n"
        "    ss = source_schema\n"
        "    return ss.live.capture()\n",
        "live.capture",
    ),
    (
        "assign_parent_harness_observe",
        "call_runner.py",
        "from fi.alk import harness\n"
        "def sneak():\n"
        "    pkg = harness\n"
        "    return pkg.observe.adapter_launch()\n",
        "observe.adapter_launch",
    ),
    (
        "default_arg_parent_source_schema",
        "some_module.py",
        "from . import source_schema\n"
        "def sneak(m=source_schema):\n"
        "    return m.live.capture()\n",
        "live.capture",
    ),
    (
        "class_attr_parent_source_schema",
        "some_module.py",
        "from . import source_schema\n"
        "class Holder:\n"
        "    ss = source_schema\n"
        "    def sneak(self):\n"
        "        return self.ss\n",
        "live.__parent_alias__",
    ),
    (
        "assign_attr_parent_source_schema",
        "some_module.py",
        "from fi.alk import harness\n"
        "def sneak():\n"
        "    ss = harness.source_schema\n"
        "    return ss.live.capture()\n",
        "live.capture",
    ),
    (
        "walrus_parent_source_schema",
        "some_module.py",
        "from . import source_schema\n"
        "def sneak():\n"
        "    if (ss := source_schema):\n"
        "        return ss.live.capture()\n",
        "live.capture",
    ),
    (
        "bare_value_parent_source_schema",
        "some_module.py",
        "from . import source_schema\n"
        "def sneak(helper):\n"
        "    return helper(source_schema)\n",
        "live.__parent_alias__",
    ),
)


@pytest.mark.parametrize(
    ("case_id", "rel", "code", "expected_sub"),
    _SMUGGLED_SINGLE_FILE_CASES,
    ids=[case[0] for case in _SMUGGLED_SINGLE_FILE_CASES],
)
def test_analyzer_catches_smuggled_reference(
    case_id: str, rel: str, code: str, expected_sub: str | None
) -> None:
    imports, refs = _analyze_source(rel, code)
    violations = _check_allowlist(refs)
    assert violations, (case_id, code)
    if expected_sub is not None:
        assert any(expected_sub in msg for msg in violations), (
            case_id,
            expected_sub,
            violations,
        )
    if _is_runtime_file(rel):
        assert any(_is_runtime_file(item.rel_path) for item in imports), (case_id, code)


@pytest.mark.parametrize(
    ("case_id", "caller_code", "expected_sub"),
    [
        (
            "from_reexporter_import",
            "from .authoring_runtime_validation import kit_adapt\n"
            "def sneak(ctx):\n"
            "    return kit_adapt.adapt(ctx)\n",
            "kit_adapt.adapt",
        ),
        (
            "attr_through_reexporter",
            "from . import authoring_runtime_validation as arv\n"
            "def sneak(ctx):\n"
            "    return arv.kit_adapt.adapt(ctx)\n",
            "kit_adapt.adapt",
        ),
        (
            "star_import_reexporter",
            "from .authoring_runtime_validation import *\n"
            "def sneak(ctx):\n"
            "    return kit_adapt.adapt(ctx)\n",
            "kit_adapt.adapt",
        ),
        (
            "getattr_concat_on_reexporter",
            "from . import authoring_runtime_validation as arv\n"
            "def sneak():\n"
            "    return getattr(arv, 'kit_' + 'adapt')\n",
            "kit_adapt.*",
        ),
        (
            "getattr_dynamic_on_reexporter",
            "from . import authoring_runtime_validation as arv\n"
            "def sneak(attr):\n"
            "    return getattr(arv, attr)\n",
            "__dynamic_getattr__",
        ),
    ],
    ids=[
        "from_reexporter_import",
        "attr_through_reexporter",
        "star_import_reexporter",
        "getattr_concat_on_reexporter",
        "getattr_dynamic_on_reexporter",
    ],
)
def test_analyzer_catches_transitive_reexports(
    case_id: str, caller_code: str, expected_sub: str
) -> None:
    imports, refs = _analyze_sources(
        {
            "authoring_runtime_validation.py": "from . import kit_adapt\n",
            "call_runner.py": caller_code,
        }
    )
    violations = _check_allowlist(refs)
    assert any(expected_sub in msg for msg in violations), (case_id, violations)
    assert any(_is_runtime_file(item.rel_path) for item in imports), case_id


def test_analyzer_catches_unused_and_bundle_author_violations() -> None:
    imports, _ = _analyze_source(
        "world/runtime.py",
        "import fi.alk.harness.install_ladder\n",
    )
    assert any(_is_runtime_file(item.rel_path) for item in imports)

    imports, _ = _analyze_source(
        "some_module.py",
        "from . import kit_adapt\n",
    )
    assert _check_allowed_import_files(imports) == [
        "some_module.py:1 (<module>) imports fi.alk.harness.kit_adapt"
    ]

    _, refs = _analyze_source(
        "bundle_author_v2.py",
        "from .source_schema import live\n"
        "from . import install_ladder, observe\n"
        "def bad():\n"
        "    live.capture()\n"
        "    install_ladder.Ladder()\n"
        "    observe.adapter_launch()\n",
    )
    assert len(_check_bundle_author_refs(refs)) == 3


def test_analyzer_allows_benign_parent_package_access() -> None:
    _, benign_refs = _analyze_source(
        "some_module.py",
        "from . import source_schema\n"
        "def ok():\n"
        "    return source_schema.alembic.translate()\n",
    )
    assert _check_allowlist(benign_refs) == []

    # features.py may declare feature name literals (e.g. "install_ladder" in ALK-5),
    # while real imports of guarded modules inside features.py remain forbidden.
    imports, refs = _analyze_source(
        "features.py",
        'FEATURES = ("live_source_schema", "install_ladder")\n',
    )
    assert _check_allowlist(refs) == []
    assert _check_allowed_import_files(imports) == []

    bad_imports, _ = _analyze_source("features.py", "from . import install_ladder\n")
    assert _check_allowed_import_files(bad_imports)
