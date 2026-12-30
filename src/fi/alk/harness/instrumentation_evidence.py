from __future__ import annotations

import ast
import json
import os
import re
import stat
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Iterable, Sequence

from .generated_runtime import NODE_LANGUAGES
from .import_lines import import_lines
from .js_scan import (
    JS_SCRIPT_SUFFIXES,
    is_js_built_or_config_path,
    is_js_test_path,
    scan_js_instrumentation_imports,
)
from . import workspace_glob
from .python_source import EscapeBudget, ParseBudget, parsed_or_syntax_error, read_module
from .source_folder import is_within
from .source_schema.ddl import safe_schema_name

_SKIPPED_DIRECTORIES = {
    ".git",
    ".hg",
    ".mypy_cache",
    ".pytest_cache",
    ".tox",
    ".venv",
    "__pycache__",
    "build",
    "dist",
    "env",
    "node_modules",
    "site-packages",
    "venv",
}
# A file that names none of these can't import them, so it isn't parsed.
_NAMES = (b"fi_instrumentation", b"traceai_", b"opentelemetry")
_OTEL_SDK_TRACE = "opentelemetry.sdk.trace"
_OTEL_OTLP_EXPORTER = "opentelemetry.exporter.otlp"
_OTEL_GRPC_EXPORTER = "opentelemetry.exporter.otlp.proto.grpc"
# A Node agent names its tracing in its package.json. Only a folder with no Python file is read
# so, so a Python agent beside a JavaScript frontend keeps the answer its imports give.
_PACKAGE_JSON = "package.json"
# An honest manifest is a few KB; a larger one is read as no manifest.
_LARGEST_PACKAGE_JSON = 64 * 1024
_DEPENDENCY_FIELDS = ("dependencies", "devDependencies", "optionalDependencies")
_ALL_DEPENDENCY_FIELDS = (*_DEPENDENCY_FIELDS, "peerDependencies")
_TRACEAI_SCOPE = "@traceai/"
# Runtimes whose built-in Future AGI sink emits traceAI's spans (`fi.span.kind`, the model, the
# token counts), named one by one.
_TRACEAI_PACKAGES = frozenset({"@future-agi/omega-runtime"})
# The Node SDKs whose spans an exporter sends; the web SDK traces a browser, not the agent.
_NODE_OTEL_SDKS = frozenset(
    {
        "@opentelemetry/sdk-trace-base",
        "@opentelemetry/sdk-trace-node",
        "@opentelemetry/sdk-node",
    }
)
# The OTLP exporter whose body the sandbox's Node hook can mark: JSON over HTTP. The protobuf and
# gRPC exporters would send spans no call is stamped on, so they read as untraced, as gRPC does
# for Python.
_NODE_JSON_EXPORTER = "@opentelemetry/exporter-trace-otlp-http"
# The planner's names for Node, and Bun.
_JAVASCRIPT_LANGUAGES = NODE_LANGUAGES | {"bun"}
# A workspace root's member patterns are read up to these bounds.
_WORKSPACE_PATTERNS = 256
_WORKSPACE_PATTERN_LENGTH = 256
_LEADING_SLASH = re.compile(r"^\.?/+")
_JAVASCRIPT_LAUNCHERS = frozenset({"node", "bun"})
# A package manager starts the package the planner builds; the planner names its language.
_PACKAGE_LAUNCHERS = frozenset({"npm", "pnpm", "yarn"})
_SCRIPT_INST_MAX_FILES = 2_000
_SCRIPT_INST_MAX_FILE_BYTES = 1_048_576
_SCRIPT_INST_MAX_TOTAL_BYTES = 16 * 1024 * 1024
_SCRIPT_INST_MAX_LINE_BYTES = 65_536
_SCRIPT_INST_MAX_WORK = 256_000_000


class _ScriptOverBudget(Exception):
    pass


class _ScriptWork:
    def __init__(self, limit: int) -> None:
        self._spent = 0
        self._limit = limit

    @property
    def spent(self) -> int:
        return self._spent

    def charge(self, amount: int) -> None:
        self._spent += amount
        if self._spent > self._limit:
            raise _ScriptOverBudget()
_SCRIPT_SIDE_DIRECTORIES = frozenset(
    {
        "tests",
        "test",
        "__tests__",
        "examples",
        "example",
        "samples",
        "sample",
        "demos",
        "demo",
        "docs",
        "doc",
        "evals",
        "eval",
        "scripts",
        "legacy",
        "notebooks",
        "vendor",
        "vendored",
        "third_party",
        "external",
        "contrib",
        "experiments",
        "benchmarks",
        "archive",
    }
)


def detect_instrumentation(
    source_root: Path | None, reached: Iterable[Path] = (), *, manifests: bool = True
) -> str:
    """How the agent is traced, from its imports: the files in ``source_root``, and the Python
    files in ``reached``, the code it imports from elsewhere in the repository, under one budget.
    With no Python file to read, and ``manifests``, from the packages the folder's package.json
    depends on: only while the runtime is unknown, since a Python runtime never runs them.
    Returns ``"unknown"`` instead of ``"none"`` when the scan left code or a manifest unread.
    """
    if source_root is None:
        return "none"
    imported, python_read, incomplete = _scan_python_imports(source_root.resolve(), reached)
    if not python_read:
        if manifests:
            manifest_answer = _node_instrumentation(source_root.resolve())
            if manifest_answer != "none":
                return manifest_answer
        return "unknown" if incomplete else "none"
    if any(
        name.split(".")[0] == "fi_instrumentation"
        or name.split(".")[0].startswith("traceai_")
        for name in imported
    ):
        return "traceai"
    if not any(_within(name, _OTEL_SDK_TRACE) for name in imported):
        return "unknown" if incomplete else "none"
    # Only OTLP exporters decide the protocol; a console, Zipkin or Prometheus
    # exporter next to the gRPC one still leaves the gRPC exporter as the only OTLP one.
    exporters = {name for name in imported if _within(name, _OTEL_OTLP_EXPORTER)}
    leaves = {
        name
        for name in exporters
        if not any(other.startswith(name + ".") for other in exporters)
    }
    if leaves and all(_within(name, _OTEL_GRPC_EXPORTER) for name in leaves):
        return "unknown" if incomplete else "none"
    return "opentelemetry"


def _resolve_build_context(root: Path, build_context: Path | str | None) -> Path | None:
    if build_context is None:
        return root
    if isinstance(build_context, Path):
        candidate = (
            build_context.resolve()
            if build_context.is_absolute()
            else (root / build_context).resolve()
        )
    else:
        text = build_context.strip()
        if not text:
            return root
        raw = Path(text)
        candidate = raw.resolve() if raw.is_absolute() else (root / raw).resolve()
    if not candidate.is_relative_to(root):
        return None
    return candidate


def detect_node_instrumentation(
    source_root: Path,
    workdir: str,
    *,
    build_context: Path | str | None = None,
) -> str:
    """How a Node or Bun agent is traced, whatever other files its folder holds: from its package,
    the nearest package.json at ``runtime.workdir`` or above it, and from the workspace root just
    above that package when the root's ``workspaces`` names it AND the workspace root is within
    ``build_context`` (an in-source component path, defaulting to ``source_root``). When
    ``build_context`` resolves outside ``source_root``, workspace-root hoisting is skipped while
    the package's own manifest is still read. A manifest above that names no such member is
    another project's. Nothing above the repository is read.
    """
    root = source_root.resolve()
    context_root = _resolve_build_context(root, build_context)
    folder = (root / (workdir.strip() or ".")).resolve()
    if not folder.is_relative_to(root):
        return "none"
    package = next(
        (candidate for candidate in (folder, *folder.parents)
         if candidate.is_relative_to(root) and _manifest_exists(candidate)),
        None,
    )
    if package is None:
        return "none"
    # An unread manifest (a link, or past the size limit) still marks the package.
    pkg_manifest, unread = _read_package_manifest(package / _PACKAGE_JSON)
    dependencies = package_dependencies(pkg_manifest)
    above = next(
        (candidate for candidate in package.parents
         if candidate.is_relative_to(root) and _manifest_exists(candidate)),
        None,
    )
    if (
        above is not None
        and context_root is not None
        and above.is_relative_to(context_root)
    ):
        workspace, above_unread = _read_package_manifest(above / _PACKAGE_JSON)
        unread = unread or above_unread
        if names_workspace_member(workspace, package.relative_to(above).as_posix()):
            dependencies |= package_dependencies(workspace)
    answer = _node_answer(dependencies)
    return "unknown" if answer == "none" and unread else answer


def runs_javascript(language: str, command: Sequence[str]) -> bool | None:
    """Whether the selected runtime is Node or Bun: by its language, the planner's names for Node
    included, or with none by its command. None when it names neither, or when a package manager
    starts it: the package it starts decides."""
    language = language.strip().lower()
    if language:
        return language in _JAVASCRIPT_LANGUAGES
    if command:
        launcher = Path(str(command[0])).name.lower()
        return None if launcher in _PACKAGE_LAUNCHERS else launcher in _JAVASCRIPT_LAUNCHERS
    return None


def reads_python(source_root: Path, reached: Iterable[Path] = ()) -> bool:
    """Whether ``detect_instrumentation`` finds a Python file to read here; nothing is parsed."""
    root = source_root.resolve()
    return next(iter(_python_folders(root)), None) is not None or any(
        path.suffix == ".py" and not is_within(path, root) for path in reached
    )


def _manifest_exists(folder: Path) -> bool:
    try:
        (folder / _PACKAGE_JSON).lstat()
    except OSError:
        return False
    return True


def names_workspace_member(workspace: dict[str, Any], member: str) -> bool:
    """Whether a workspace root's ``workspaces`` (a list, or Yarn's ``{"packages": [...]}``)
    names the member folder, written relative to the root, as npm's ``@npmcli/map-workspaces``
    maps it. A positive pattern takes back, whole, a preceding negation that its text matches; a
    negation still standing then drops each positive whose text it matches, and ignores the
    folders it matches. A field that costs more than the budget to read names no member."""
    patterns = workspace.get("workspaces")
    if isinstance(patterns, dict):
        patterns = patterns.get("packages")
    if not isinstance(patterns, list) or "node_modules" in member.split("/"):
        return False
    budget = workspace_glob.Budget()
    try:
        return _maps_member(patterns[:_WORKSPACE_PATTERNS], member, budget)
    except workspace_glob.TooCostly:
        return False


def _maps_member(patterns: list[Any], member: str, budget: workspace_glob.Budget) -> bool:
    def matches(pattern: str, path: str, *, folder: bool = False, dot: bool = False) -> bool:
        return workspace_glob.matches(pattern, path, budget, dot=dot, folder=folder)

    included: list[str] = []
    excluded: list[str] = []
    for pattern in patterns:
        if not isinstance(pattern, str) or len(pattern) > _WORKSPACE_PATTERN_LENGTH:
            continue
        bangs = len(pattern) - len(pattern.lstrip("!"))
        # An odd number of `!` negates; a leading `/` or `./` is dropped.
        spelled = _LEADING_SLASH.sub("", pattern[bangs:])
        if bangs % 2:
            excluded.append(spelled)
            continue
        index = 0
        while index < len(excluded):
            if matches(excluded[index], spelled):
                # npm removes it in place and steps on, so the negation after it is not tested.
                del excluded[index]
            index += 1
        included.append(spelled)
    included = [
        pattern.replace("\\", "/")
        for pattern in included
        if pattern and not any(matches(negation, pattern) for negation in excluded)
    ]
    return any(matches(pattern, member, folder=True) for pattern in included) and not any(
        matches(negation, member, folder=True, dot=True) for negation in excluded
    )


def _node_instrumentation(root: Path) -> str:
    """How a Node agent is traced, from the packages its package.json depends on."""
    manifest, unread = _read_package_manifest(root / _PACKAGE_JSON)
    answer = _node_answer(package_dependencies(manifest))
    return "unknown" if answer == "none" and unread else answer


def _script_has_long_line(data: bytes) -> bool:
    start = 0
    while True:
        newline = data.find(b"\n", start)
        end = len(data) if newline < 0 else newline
        if end - start > _SCRIPT_INST_MAX_LINE_BYTES:
            return True
        if newline < 0:
            return False
        start = newline + 1


def _read_regular_bytes(path: str, limit: int) -> bytes | None:
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            return None
        chunks: list[bytes] = []
        remaining = limit
        while remaining > 0:
            chunk = os.read(descriptor, min(remaining, 1_048_576))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)
    except OSError:
        return None
    finally:
        os.close(descriptor)


def detect_script_instrumentation(
    source_root: Path | None,
    subfolder: str | None = "",
    *,
    build_context: Path | str | None = None,
) -> str:
    """How a JS/TS agent is traced: from its package.json (with workspace hoisting only when the
    in-source ``build_context`` contains the workspace root; an outside ``build_context`` skips
    hoisting while still reading the package's own manifest) and non-side static/dynamic
    `import()` / `require()` specifiers under ``subfolder``."""
    if source_root is None:
        return "none"
    root = source_root.resolve()
    workdir = (subfolder or "").strip()
    manifest_answer = detect_node_instrumentation(
        root, workdir or ".", build_context=build_context
    )
    if manifest_answer == "traceai":
        return "traceai"
    folder = (root / (workdir or ".")).resolve()
    if not folder.is_relative_to(root) or not folder.is_dir():
        return manifest_answer
    top = os.fspath(folder)
    files_read = 0
    bytes_read = 0
    otel_packages: set[str] = set()
    stopped = False
    unread = False
    work = _ScriptWork(_SCRIPT_INST_MAX_WORK)

    def _walk_error(_exc: OSError) -> None:
        nonlocal unread
        unread = True

    for directory, subdirectories, files in os.walk(top, followlinks=False, onerror=_walk_error):
        subdirectories[:] = sorted(
            name
            for name in subdirectories
            if name not in _SKIPPED_DIRECTORIES
            and name not in _SCRIPT_SIDE_DIRECTORIES
            and not name.startswith(".")
            and not os.path.islink(os.path.join(directory, name))
        )
        rel_dir = os.path.relpath(directory, top).replace("\\", "/")
        for file_name in sorted(files):
            if not file_name.endswith(JS_SCRIPT_SUFFIXES) or file_name.startswith("."):
                continue
            rel_path = file_name if rel_dir == "." else f"{rel_dir}/{file_name}"
            if is_js_built_or_config_path(rel_path) or is_js_test_path(rel_path):
                continue
            if files_read >= _SCRIPT_INST_MAX_FILES:
                stopped = True
                unread = True
                break
            files_read += 1
            remaining = min(
                _SCRIPT_INST_MAX_FILE_BYTES + 1,
                _SCRIPT_INST_MAX_TOTAL_BYTES - bytes_read + 1,
            )
            if remaining <= 0:
                stopped = True
                unread = True
                break
            data = _read_regular_bytes(os.path.join(directory, file_name), remaining)
            if data is None or len(data) > _SCRIPT_INST_MAX_FILE_BYTES:
                unread = True
                continue
            bytes_read += len(data)
            if bytes_read > _SCRIPT_INST_MAX_TOTAL_BYTES:
                stopped = True
                unread = True
                break
            if _script_has_long_line(data):
                unread = True
                continue
            try:
                specs = scan_js_instrumentation_imports(data, work=work)
            except _ScriptOverBudget:
                stopped = True
                unread = True
                break
            for spec in specs:
                if spec.startswith(_TRACEAI_SCOPE) or spec in _TRACEAI_PACKAGES:
                    return "traceai"
                if spec.startswith("@opentelemetry/"):
                    parts = spec.split("/")
                    if len(parts) >= 2:
                        otel_packages.add(f"{parts[0]}/{parts[1]}")
        if stopped:
            break
    if otel_packages & _NODE_OTEL_SDKS and _NODE_JSON_EXPORTER in otel_packages:
        return "opentelemetry"
    if manifest_answer != "none":
        return manifest_answer
    return "unknown" if unread else "none"


def _node_answer(dependencies: set[str]) -> str:
    if dependencies & _TRACEAI_PACKAGES or any(
        name.startswith(_TRACEAI_SCOPE) for name in dependencies
    ):
        return "traceai"
    if dependencies & _NODE_OTEL_SDKS and _NODE_JSON_EXPORTER in dependencies:
        return "opentelemetry"
    return "none"


def _read_package_manifest(path: Path) -> tuple[dict[str, Any], bool]:
    """A package.json's fields and whether an existing manifest could not be read."""
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return {}, False
    except OSError:
        return {}, True
    try:
        if not stat.S_ISREG(mode):
            return {}, True
        with path.open("rb") as handle:
            raw = handle.read(_LARGEST_PACKAGE_JSON + 1)
        if len(raw) > _LARGEST_PACKAGE_JSON:
            return {}, True
        manifest = json.loads(raw)
    except (OSError, ValueError, RecursionError):
        return {}, True
    if not isinstance(manifest, dict):
        return {}, True
    return manifest, False


def package_manifest(path: Path) -> dict[str, Any]:
    """A package.json's fields; none for a link, a non-file, or one too large to read."""
    manifest, _ = _read_package_manifest(path)
    return manifest


def package_dependencies(
    *manifests: Mapping[str, Any],
    include_peer: bool = False,
) -> set[str]:
    """The package names declared in dependency sections across the given manifests."""
    fields = _ALL_DEPENDENCY_FIELDS if include_peer else _DEPENDENCY_FIELDS
    names: set[str] = set()
    for manifest in manifests:
        for field in fields:
            declared = manifest.get(field)
            if isinstance(declared, Mapping):
                names.update(
                    name for name in declared if isinstance(name, str) and name
                )
    return names


_SEARCH_PATH_RE = re.compile(
    r"^\s*SET\s+(?:(?:SESSION|LOCAL)\s+)?search_path\s*(?:TO|=)\s*([A-Za-z_][A-Za-z0-9_]{0,62})(?:\s*(?:,|;|$))",
    re.IGNORECASE | re.ASCII,
)
_SEARCH_PATH_OPTION_RE = re.compile(
    r"(?:^|\s|=)-c\s*search_path\s*=\s*([A-Za-z_][A-Za-z0-9_]{0,62})(?:,|\s|$)",
    re.IGNORECASE | re.ASCII,
)


def uses_langgraph_postgres_checkpointer(
    root: Path, reached: Iterable[Path] = ()
) -> bool:
    """Whether any non-TYPE_CHECKING Python import references ``langgraph.checkpoint.postgres``
    (excluding ``.shallow``, whose ``checkpoints`` table has a different schema)."""
    imported, _ = _python_imports(root, reached=reached, needles=(b"langgraph",))
    return any(
        _within(name, "langgraph.checkpoint.postgres")
        and not _within(name, "langgraph.checkpoint.postgres.shallow")
        for name in imported
    )


def uses_langchain_chat_models(
    root: Path, reached: Iterable[Path] = ()
) -> bool:
    """Whether any non-TYPE_CHECKING Python import references ``langchain.chat_models``
    or imports ``init_chat_model``."""
    imported, _ = _python_imports(
        root, reached=reached, needles=(b"langchain", b"init_chat_model")
    )
    return any(
        _within(name, "langchain.chat_models")
        or name == "init_chat_model"
        or name.endswith(".init_chat_model")
        for name in imported
    )


def langgraph_checkpoint_schemas(
    root: Path, reached: Iterable[Path] = ()
) -> tuple[str, ...]:
    """Custom Postgres schemas targeted by static ``search_path`` literals in the agent's Python
    source (``SET [SESSION|LOCAL] search_path TO/= <schema>`` or libpq ``-c search_path=<schema>``),
    filtered through ``safe_schema_name``."""
    # Shortcut: scans all Python files in the agent repo for static `search_path` literals rather
    # than proving dataflow into `AsyncPostgresSaver`. Dynamic/parameterized forms (`%s`, f-strings)
    # and `set_config('search_path', ...)` are not evaluated, and a non-checkpointer `search_path`
    # literal (e.g. in Alembic or a helper) will also have inert checkpoint tables pre-seeded.
    found: set[str] = set()
    budget = ParseBudget()
    escapes = EscapeBudget(reader="search_path scan")

    def _scan_file(path: Path) -> None:
        text = read_module(
            path,
            needles=(b"search_path", b"SEARCH_PATH"),
            escapes=escapes,
            also=(also := []),
        )
        if text is None:
            return
        for reading in (text, *also):
            if not budget.spend(reading):
                continue
            tree = parsed_or_syntax_error(reading)
            if not isinstance(tree, ast.Module):
                continue
            pending: list[ast.AST] = [tree]
            while pending:
                node = pending.pop()
                if isinstance(node, ast.JoinedStr):
                    # f-strings like f"SET search_path TO app{env}" have dynamic schema names.
                    continue
                if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                    # Bare string statements (module/class/function docstrings) are not executed SQL.
                    continue
                if isinstance(node, ast.If) and _is_type_checking(node.test):
                    pending.extend(node.orelse)
                    continue
                if isinstance(node, ast.Constant) and isinstance(node.value, str):
                    for pattern in (_SEARCH_PATH_RE, _SEARCH_PATH_OPTION_RE):
                        for match in pattern.finditer(node.value):
                            raw_schema = match.group(1)
                            if safe_schema_name(raw_schema):
                                found.add(raw_schema.lower())
                else:
                    pending.extend(ast.iter_child_nodes(node))

    for directory, files in _python_folders(root, every=True):
        for file_name in sorted(files):
            if file_name.endswith(".py"):
                _scan_file(directory / file_name)
    for path in sorted(reached):
        if path.suffix == ".py" and not is_within(path, root):
            _scan_file(path)
    return tuple(sorted(found))


def _python_imports(
    root: Path,
    reached: Iterable[Path] = (),
    *,
    needles: tuple[bytes, ...] = _NAMES,
) -> tuple[set[str], bool]:
    """The modules the Python files import, and whether there was any Python file to read."""
    imported, python_read, _ = _scan_python_imports(root, reached, needles=needles)
    return imported, python_read


def _scan_python_imports(
    root: Path,
    reached: Iterable[Path] = (),
    *,
    needles: tuple[bytes, ...] = _NAMES,
) -> tuple[set[str], bool, bool]:
    """The modules the Python files import, whether any Python file existed, and whether any
    directory or file was left unread."""
    python_read = False
    imported: set[str] = set()
    local: set[str] = set()
    unread: list[Path] = []
    walk_errors: list[OSError] = []
    budget = ParseBudget()
    escapes = EscapeBudget(reader="instrumentation scan")
    for directory, files in _python_folders(root, every=True, onerror=walk_errors.append):
        if directory.parent == root and "__init__.py" in files:
            # Only a package at the top of the repository sits ahead of the
            # installed one; app/opentelemetry is imported as app.opentelemetry.
            local.add(directory.name)
        for file_name in sorted(files):
            if not file_name.endswith(".py"):
                continue
            python_read = True
            if directory == root:
                # Only a module at the top of the repository sits ahead of the
                # installed package on the import path.
                local.add(file_name[: -len(".py")])
            _read_imports(
                directory / file_name,
                budget,
                escapes,
                imported,
                needles=needles,
                unread=unread,
            )
    for path in sorted(reached):
        # The folder's own files were read above.
        if path.suffix == ".py" and not is_within(path, root):
            python_read = True
            _read_imports(path, budget, escapes, imported, needles=needles, unread=unread)
    return (
        {name for name in imported if name.split(".")[0] not in local},
        python_read,
        bool(unread) or bool(walk_errors),
    )


def _python_folders(
    root: Path,
    *,
    every: bool = False,
    onerror: Any = None,
) -> Iterable[tuple[Path, list[str]]]:
    """The folders the scan reads, each with its files: those holding a ``.py`` file, or with
    ``every`` all of them. An installed package (a ``.dist-info`` beside it) and the skipped
    names are not entered."""
    try:
        walk_iter = os.walk(root, onerror=onerror) if onerror is not None else os.walk(root)
    except TypeError:
        walk_iter = os.walk(root)
    for directory, subdirectories, files in walk_iter:
        if Path(directory) != root and any(
            name.endswith(".dist-info") for name in subdirectories
        ):
            subdirectories[:] = []
            continue
        # In name order: past the total, what's read mustn't depend on how the disk lists it.
        subdirectories[:] = sorted(
            name for name in subdirectories if name not in _SKIPPED_DIRECTORIES
        )
        if every or any(name.endswith(".py") for name in files):
            yield Path(directory), files


def _read_imports(
    path: Path,
    budget: ParseBudget,
    escapes: EscapeBudget,
    imported: set[str],
    *,
    needles: tuple[bytes, ...] = _NAMES,
    unread: list[Path] | None = None,
) -> None:
    text = read_module(
        path, needles=needles, escapes=escapes, also=(also := []), unread=unread
    )
    if text is None:
        return
    # An import and `python file.py` can read a crafted file two ways: each reading on its own.
    for reading in (text, *also):
        if not budget.spend(reading):
            if unread is not None:
                unread.append(path)
            continue
        tree = parsed_or_syntax_error(reading)
        if isinstance(tree, ast.Module):
            imported.update(_imports(tree))
        elif isinstance(tree, SyntaxError):
            # A file the kit's own Python can't parse still imports what it imports: the line
            # search reads its absolute imports, so tracing there is not missed.
            imported.update(name for level, name in import_lines(reading) if not level)
        elif unread is not None:
            unread.append(path)


def _imports(tree: ast.AST) -> set[str]:
    found: set[str] = set()
    # An explicit stack, because a generated file can nest deeper than the
    # interpreter's recursion limit.
    pending = [tree]
    while pending:
        node = pending.pop()
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            found.add(node.module)
            found.update(f"{node.module}.{alias.name}" for alias in node.names)
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.If) and _is_type_checking(child.test):
                pending.extend(child.orelse)
                continue
            pending.append(child)
    return found


def _is_type_checking(test: ast.expr) -> bool:
    return (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING") or (
        isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"
    )


def _within(name: str, package: str) -> bool:
    return name == package or name.startswith(package + ".")
