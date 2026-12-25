"""Multi-language AST and structural code summary helper (stdlib-only)."""

from __future__ import annotations

import ast
import dataclasses
import re


@dataclasses.dataclass(frozen=True)
class AstSummary:
    """Lightweight structural summary of parsed source code."""

    language: str
    valid: bool
    functions: list[str]
    classes: list[str]
    imports: list[str]
    errors: list[str]


_JS_FUNC_RE = re.compile(r"\bfunction\s+([A-Za-z_$][\w$]*)\s*\(")
_JS_CLASS_RE = re.compile(r"\bclass\s+([A-Za-z_$][\w$]*)")
_JS_IMPORT_RE = re.compile(r"""\bimport\b.+?\bfrom\s+['"]([^'"]+)['"]""")
_GO_FUNC_RE = re.compile(r"\bfunc\s+(?:\([^)]*\)\s*)?([A-Za-z_]\w*)\s*\(")
_GO_TYPE_RE = re.compile(r"\btype\s+([A-Za-z_]\w*)\s+struct\b")
_RUST_FN_RE = re.compile(r"\bfn\s+([A-Za-z_]\w*)\s*[<(]")
_RUST_STRUCT_RE = re.compile(r"\bstruct\s+([A-Za-z_]\w*)")


def _balanced_delimiters(code: str) -> bool:
    pairs = {"(": ")", "[": "]", "{": "}"}
    closing = set(pairs.values())
    stack: list[str] = []
    for ch in code:
        if ch in pairs:
            stack.append(pairs[ch])
        elif ch in closing:
            if not stack or stack.pop() != ch:
                return False
    return not stack


def parse_ast(code: str, *, language: str = "python") -> AstSummary:
    """Parse ``code`` into an ``AstSummary`` for Python, JavaScript, TypeScript, Go, or Rust."""
    lang = language.strip().lower()
    if lang == "python":
        try:
            tree = ast.parse(code)
        except SyntaxError as exc:
            return AstSummary(
                language=lang,
                valid=False,
                functions=[],
                classes=[],
                imports=[],
                errors=[f"SyntaxError line {exc.lineno}: {exc.msg}"],
            )
        functions = [
            node.name
            for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        ]
        classes = [node.name for node in ast.walk(tree) if isinstance(node, ast.ClassDef)]
        imports: list[str] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imports.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imports.append(node.module)
        return AstSummary(
            language=lang,
            valid=True,
            functions=functions,
            classes=classes,
            imports=imports,
            errors=[],
        )

    valid = _balanced_delimiters(code)
    errors = [] if valid else ["Unbalanced delimiters detected."]
    if lang in {"javascript", "js", "typescript", "ts"}:
        return AstSummary(
            language=lang,
            valid=valid,
            functions=_JS_FUNC_RE.findall(code),
            classes=_JS_CLASS_RE.findall(code),
            imports=_JS_IMPORT_RE.findall(code),
            errors=errors,
        )
    if lang == "go":
        return AstSummary(
            language=lang,
            valid=valid,
            functions=_GO_FUNC_RE.findall(code),
            classes=_GO_TYPE_RE.findall(code),
            imports=[],
            errors=errors,
        )
    if lang == "rust":
        return AstSummary(
            language=lang,
            valid=valid,
            functions=_RUST_FN_RE.findall(code),
            classes=_RUST_STRUCT_RE.findall(code),
            imports=[],
            errors=errors,
        )
    raise ValueError(f"Unsupported language {language!r}")
