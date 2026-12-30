"""Deterministic container packaging for repositories that ship no container metadata.

The adapter packages a submitted process; it never generates application behavior.  It accepts
only dependency and entrypoint conventions that can be proven from files in the repository, and
stages a sanitized build context outside the submitted checkout so generated files and secret
configuration never mutate or enter the customer's source tree.
"""

from __future__ import annotations

import hashlib
import importlib.metadata
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import urllib.parse
from collections import deque
from collections.abc import Callable, Collection, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar

from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name

if TYPE_CHECKING:
    from packaging.specifiers import SpecifierSet

from .compose_discovery import (
    COMPOSE_WALK_MAX_DIRS,
    ancestor_dirs_within,
    has_compose_file,
)
from .diagnostics import DiagnosticLocation, RepairOwner
from .failure_reasons import (
    FailureReason,
    ReasonCode,
    find_pyproject_line,
    find_pyproject_optional_dependency_line,
    portable_candidates,
    specifier_admits_minor,
)
from .public_material import (
    inspect_public_file,
    is_clean_https_index_url,
    is_public_npm_config,
    is_public_pem,
)

GENERATED_DOCKERFILE = ".alk-generated.Dockerfile"
GENERATED_PLAN = "generated-runtime.json"
_MAX_FILES = 20_000
_MAX_FILE_BYTES = 64 * 1024 * 1024
_MAX_CONTEXT_BYTES = 512 * 1024 * 1024
_IGNORED_DIRECTORIES = {
    ".git",
    ".hg",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".svn",
    ".tox",
    ".venv",
    "__pycache__",
    "node_modules",
}
_SECRET_NAMES = {
    ".env",
    ".npmrc",
    ".pypirc",
    "credentials",
    "credentials.json",
    "id_rsa",
    "id_ed25519",
}
_SECRET_SUFFIXES = {".key", ".p12", ".pem", ".pfx"}

_PYTHON_ENTRYPOINTS = ("agent.py", "main.py", "app.py", "bot.py", "server.py")
_NODE_ENTRYPOINTS = ("agent.js", "index.js", "main.js", "server.js")


class GeneratedRuntimeError(ValueError):
    """The repository cannot be packaged without unsafe or ambiguous guessing."""

    def __init__(
        self,
        *args: object,
        reason: FailureReason | None = None,
    ) -> None:
        self.reason = reason
        super().__init__(*args)


@dataclass(frozen=True)
class PythonExtraSelection:
    names: tuple[str, ...] = ()
    all_packages: bool = False

    @property
    def uv_arguments(self) -> list[str]:
        return (["--all-packages"] if self.all_packages else []) + [
            value for name in self.names for value in ("--extra", name)
        ]


@dataclass(frozen=True)
class GeneratedRuntimePlan:
    language: str
    component: str
    version: str
    dependency_file: str
    install_strategy: str
    extras: tuple[str, ...]
    command: tuple[str, ...]
    context_excludes: tuple[str, ...]
    dockerfile: str
    context_directory: str = ""

    @property
    def fingerprint(self) -> str:
        payload = asdict(self)
        payload.pop("context_directory", None)
        return hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()


def can_generate_runtime(source: str | Path, runtime: Any | None = None) -> bool:
    """Whether a deterministic language manifest exists; this performs no writes."""
    try:
        detect_generated_runtime(source, runtime)
    except GeneratedRuntimeError:
        return False
    return True


# The languages the plan builds with Node.
NODE_LANGUAGES = frozenset({"node", "nodejs", "javascript", "typescript", "js", "ts"})


def planned_component(
    source: str | Path,
    runtime: Any | None = None,
    *,
    input_policy: Any | None = None,
) -> tuple[str, Path]:
    """The language (``python`` or ``node``) and the component folder the plan builds, or one
    admission error. With no language it is inferred from the component's manifests, and a
    repository root that holds none takes the one component nested in it."""
    from .input_requests import active_input_policy

    input_policy = active_input_policy(input_policy)
    root = Path(source).expanduser().resolve()
    component = _component_root(root, str(getattr(runtime, "workdir", "") or ""))
    language = str(getattr(runtime, "language", "") or "").strip().lower()
    python_markers = _python_markers(component)
    node_marker = component / "package.json"

    if language in {"python", "py"}:
        if not python_markers:
            raise GeneratedRuntimeError(
                "generated_runtime_dependency_manifest_missing: expected pyproject.toml, "
                "requirements.txt, or a Python lock file"
            )
        return "python", component
    if language in NODE_LANGUAGES:
        if not node_marker.is_file():
            raise GeneratedRuntimeError(
                "generated_runtime_dependency_manifest_missing: expected package.json"
            )
        return "node", component
    if python_markers and not node_marker.is_file():
        return "python", component
    if node_marker.is_file() and not python_markers:
        return "node", component
    if python_markers and node_marker.is_file():
        raise GeneratedRuntimeError(
            "generated_runtime_language_ambiguous: both Python and Node manifests exist; "
            "set runtime.language and runtime.workdir to the intended component"
        )
    nested = _nested_components(component)
    if len(nested) == 1 and component == root:
        return planned_component(
            root,
            _runtime_override(runtime, workdir=nested[0].relative_to(root).as_posix()),
            input_policy=input_policy,
        )
    if len(nested) > 1:
        nested_choices = [path.relative_to(root).as_posix() for path in nested[:12]]
        chosen = (
            input_policy.entrypoint_choice() if input_policy is not None else None
        )
        if chosen and chosen in nested_choices:
            return planned_component(
                root,
                _runtime_override(runtime, workdir=chosen),
                input_policy=input_policy,
            )
        choices = ", ".join(nested_choices)
        raise GeneratedRuntimeError(
            "generated_runtime_component_ambiguous: multiple runnable components found: "
            f"{choices}; set runtime.workdir"
        )
    raise GeneratedRuntimeError(
        "generated_runtime_dependency_manifest_missing: no supported Python or Node "
        "dependency manifest was found"
    )


def detect_generated_runtime(
    source: str | Path,
    runtime: Any | None = None,
    *,
    input_policy: Any | None = None,
) -> GeneratedRuntimePlan:
    """Return an auditable runtime plan, or one actionable admission error."""
    from .input_requests import active_input_policy

    input_policy = active_input_policy(input_policy)
    if (
        getattr(runtime, "execution", "auto") == "compose"
        or getattr(runtime, "compose_file", "")
        or getattr(runtime, "service", "")
        # A process named with an empty list needs nothing: only a listed name is an obligation.
        or any((getattr(runtime, "required_environment", None) or {}).values())
    ):
        raise GeneratedRuntimeError(
            "runtime_selection_unsupported: generated runtime cannot enforce selected Compose services or process obligations"
        )
    root = Path(source).expanduser().resolve()
    configured = _component_root(root, str(getattr(runtime, "workdir", "") or ""))
    language, component = planned_component(root, runtime, input_policy=input_policy)
    if component != configured:
        # The one component nested in the repository: planned with it as the workdir.
        return detect_generated_runtime(
            root,
            _runtime_override(runtime, workdir=component.relative_to(root).as_posix()),
            input_policy=input_policy,
        )

    explicit_command = _explicit_command(runtime)
    relative_component = component.relative_to(root).as_posix()
    if relative_component == ".":
        relative_component = ""
    if language == "python":
        py_override = (
            input_policy.python_version_override() if input_policy is not None else None
        )
        version = _python_language_version(
            component,
            str(getattr(runtime, "version", "") or ""),
            override=py_override,
            source_root=root,
        )
        command = explicit_command or _python_command(
            component, input_policy=input_policy
        )
        dependency, strategy, install, extras = _python_install(
            component, runtime, command, input_policy=input_policy
        )
        requirements = select_python_requirements(
            component,
            list(getattr(runtime, "requirements_files", None) or []),
            context_excludes=_context_excludes(component, runtime, dependency, command),
        )
        if requirements:
            interpreter = (
                "/app/.venv/bin/python" if strategy.startswith("uv-") else "python"
            )
            install.append("RUN pip install --no-cache-dir uv==0.8.13")
            install.append(
                "RUN "
                + shlex.join(
                    supplemental_requirements_command(interpreter, requirements)
                )
            )
            install.append(
                "RUN "
                + shlex.join(
                    [
                        "uv",
                        "pip",
                        "check",
                        "--python",
                        interpreter,
                    ]
                )
            )
        dockerfile = _python_dockerfile(version, dependency, strategy, install, command)
    else:
        version = _language_version(str(getattr(runtime, "version", "") or ""), "22")
        lockfile_override = (
            input_policy.node_lockfile_override() if input_policy is not None else None
        )
        dependency, strategy, install, runner = _node_install(
            component, node_lockfile=lockfile_override
        )
        command = explicit_command or _node_command(
            component, runner, input_policy=input_policy
        )
        install.extend(_node_build_steps(component, runner, command))
        dockerfile = _node_dockerfile(version, dependency, install, command)
        extras = []
    return GeneratedRuntimePlan(
        language=language,
        component=relative_component,
        version=version,
        dependency_file=dependency,
        install_strategy=strategy,
        extras=tuple(extras),
        command=tuple(command),
        context_excludes=_context_excludes(component, runtime, dependency, command),
        dockerfile=dockerfile,
    )


def prepare_generated_runtime(
    source: str | Path,
    destination: str | Path,
    runtime: Any | None = None,
    *,
    input_policy: Any | None = None,
) -> GeneratedRuntimePlan:
    """Detect the runtime and create its sanitized, session-owned build context."""
    source_root = Path(source).expanduser().resolve()
    destination_root = Path(destination).expanduser().resolve()
    try:
        destination_root.relative_to(source_root)
    except ValueError:
        pass
    else:
        raise GeneratedRuntimeError(
            "generated_runtime_destination_inside_source: session artifacts must be outside "
            "the submitted repository"
        )
    plan = detect_generated_runtime(source_root, runtime, input_policy=input_policy)
    component = source_root / plan.component if plan.component else source_root
    context = destination_root / "generated-runtime-context"
    if context.exists():
        shutil.rmtree(context)
    context.mkdir(parents=True)
    _copy_sanitized_context(
        component,
        context,
        plan.context_excludes,
        _required_context_paths(component, plan.dependency_file, plan.command),
    )
    context.joinpath(GENERATED_DOCKERFILE).write_text(plan.dockerfile, encoding="utf-8")
    prepared = GeneratedRuntimePlan(
        **{**asdict(plan), "context_directory": str(context)}
    )
    destination_root.mkdir(parents=True, exist_ok=True)
    destination_root.joinpath(GENERATED_PLAN).write_text(
        json.dumps(
            {
                **asdict(prepared),
                "fingerprint": prepared.fingerprint,
                "generated_files": [
                    f"generated-runtime-context/{GENERATED_DOCKERFILE}",
                    GENERATED_PLAN,
                ],
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    return prepared


def _runtime_override(runtime: Any | None, **values: str) -> Any:
    payload = {
        "language": str(getattr(runtime, "language", "") or ""),
        "version": str(getattr(runtime, "version", "") or ""),
        "workdir": str(getattr(runtime, "workdir", "") or ""),
        "command": list(getattr(runtime, "command", None) or []),
        "extras": list(getattr(runtime, "extras", None) or []),
        "requirements_files": list(getattr(runtime, "requirements_files", None) or []),
        "context_excludes": list(getattr(runtime, "context_excludes", None) or []),
    }
    payload.update(values)
    return type("RuntimeHints", (), payload)()


def _component_root(root: Path, configured: str) -> Path:
    # Understanding occasionally records ``/`` to mean "the repository root".  A generated
    # runtime can never use the sandbox filesystem root as its source component; its hard
    # boundary is the submitted checkout.  Normalize only this root sentinel while continuing
    # to reject every unrelated absolute path below.
    if configured.strip() == "/":
        return root
    # Contracts produced for a selected monorepo component sometimes retain the
    # repository-relative path with a leading slash (for example
    # ``/examples/drive_thru``).  The submitted ``root`` is already the hard
    # filesystem boundary and the selected component, so an absolute hint whose
    # final component names that root means "the selected root".  Never resolve
    # or read the absolute path itself.
    configured_path = Path(configured) if configured else None
    if (
        configured_path is not None
        and configured_path.is_absolute()
        and configured_path.name == root.name
    ):
        return root
    # The same thing is common without a leading slash: understanding runs at
    # a selected component but records its path relative to the original
    # monorepo (``examples/hotel_receptionist``).  If the submitted root already
    # ends in that exact path, it is provenance for the selected root rather
    # than a request to descend into it a second time.
    if configured_path is not None and not configured_path.is_absolute():
        configured_parts = tuple(part for part in configured_path.parts if part != ".")
        if (
            configured_parts
            and tuple(root.parts[-len(configured_parts) :]) == configured_parts
        ):
            return root
    component = (root / configured).resolve() if configured else root
    try:
        component.relative_to(root)
    except ValueError as exc:
        raise GeneratedRuntimeError(
            "generated_runtime_workdir_escapes_repository"
        ) from exc
    if not component.is_dir():
        raise GeneratedRuntimeError(
            f"generated_runtime_workdir_missing: {configured or '.'}"
        )
    return component


def _python_markers(root: Path) -> list[Path]:
    return [
        root / name
        for name in (
            "pyproject.toml",
            "requirements.txt",
            "uv.lock",
            "poetry.lock",
            "setup.py",
        )
        if root.joinpath(name).is_file()
    ]


def _nested_components(root: Path) -> list[Path]:
    """The folders one and two levels below ``root`` that hold a dependency manifest. An ignored
    folder (``node_modules``, ``.venv``, ``.git`` and the like) is passed over by its name, so
    nothing in it is listed, and a link to a folder is not followed. A folder that can't be
    listed or searched holds no component the probe can see."""
    found: set[Path] = set()
    markers = ("pyproject.toml", "requirements.txt", "setup.py", "package.json")
    for child in _unignored_folders(root):
        for folder in (child, *_unignored_folders(child)):
            # os.path.isfile reads a marker it can't reach as absent, where Path.is_file
            # raises when the folder can't be searched.
            if any(os.path.isfile(folder / marker) for marker in markers):
                found.add(folder)
    return sorted(found)


def _unignored_folders(folder: Path) -> list[Path]:
    """The folders directly in ``folder``, less the ignored ones and any link. A link to a folder
    is not followed, since it can lead out of the tree, so the folder it leads to is neither
    listed nor taken as a component. A folder that can't be listed has none; an entry whose type
    can't be read is passed over alone, and the entries after it are still read."""
    try:
        with os.scandir(folder) as listing:
            entries = list(listing)
    except OSError:
        return []
    folders: list[Path] = []
    for entry in entries:
        if entry.name in _IGNORED_DIRECTORIES:
            continue
        try:
            # The entry's own type: a link, even one to a folder, is no folder here.
            if entry.is_dir(follow_symlinks=False):
                folders.append(folder / entry.name)
        except OSError:
            continue
    return folders


def _explicit_command(runtime: Any | None) -> list[str]:
    value = getattr(runtime, "command", None)
    if not value:
        return []
    if isinstance(value, str):
        try:
            command = shlex.split(value)
        except ValueError as exc:
            raise GeneratedRuntimeError("generated_runtime_command_invalid") from exc
    else:
        command = [str(item) for item in value]
    if not command or any(not item or "\x00" in item for item in command):
        raise GeneratedRuntimeError("generated_runtime_command_invalid")
    return command


def _language_version(value: str, default: str) -> str:
    if not value:
        return default
    match = re.search(r"(?<!\d)(\d{1,2}(?:\.\d{1,2})?)(?!\d)", value)
    return match.group(1) if match else default


# Preinstalled by Dockerfile.hosted; sandbox egress blocks CPython downloads.
_NATIVE_PYTHONS = ("3.12", "3.13", "3.11", "3.14")


def is_hosted_sandbox_execution(*, require_declared_user: bool = False) -> bool:
    """Return True inside a hosted sandbox where egress blocks CPython downloads."""
    from .privilege import IsolationMode, isolation_mode
    from .secrets import is_hosted_or_sandbox_process

    hosted_flag = os.environ.get("ALK_HOSTED_EXECUTION", "").strip()
    if hosted_flag == "0":
        return False
    return (
        is_hosted_or_sandbox_process()
        or require_declared_user
        or isolation_mode() is IsolationMode.PER_USER
    )


def _minor_in_specifier(minor: str, specifier: SpecifierSet) -> bool:
    """Return True if the ``.0`` or ``.9999`` boundary release of ``minor`` satisfies ``specifier``.

    Use this helper for Python version selection (``_native_python_minor``,
    ``_docker_python``, ``install_ladder._allowed_next_pythons``), where a narrow
    patch-only constraint such as ``==3.12.10`` or ``!=3.12.0,<3.12.3`` must not
    cause selection of a moving ``3.12`` minor. For hosted admissibility checks
    (whether a project allows any patch release of a shipped minor at all), use
    ``failure_reasons.specifier_admits_minor`` instead.
    """
    from packaging.version import Version

    return Version(f"{minor}.0") in specifier or Version(f"{minor}.9999") in specifier


def _pyproject_defines_package(document: dict[str, Any]) -> bool:
    """Return True when ``pyproject.toml`` defines a Python package/runtime rather than
    only lint/test/typecheck tool configuration (for example ``[tool.ruff]``, ``[tool.pytest]``,
    or ``[tool.mypy]``)."""
    if not document:
        return False
    if isinstance(document.get("project"), dict) or isinstance(
        document.get("build-system"), dict
    ):
        return True
    tool = document.get("tool")
    if isinstance(tool, dict):
        if isinstance(tool.get("poetry"), dict) or isinstance(tool.get("uv"), dict):
            return True
    return False


def _source_has_python_escape_hatch(
    source_root: Path,
    current_root: Path,
    *,
    max_depth: int = 4,
    max_dirs: int | None = None,
) -> bool:
    """Return True when the repository has a Compose file or another runnable Python package
    (outside ``current_root``) that admits at least one shipped Python minor, or when the
    bounded repository walk is truncated.
    """
    from .static_env_runtime import (
        EXAMPLE_DIRS,
        SKIP_DIRS,
        TEST_DOC_DIRS,
    )

    try:
        repo_root = source_root.resolve()
        active_root = current_root.resolve()
    except OSError:
        return False
    if not repo_root.is_dir():
        return False

    effective_max_dirs = COMPOSE_WALK_MAX_DIRS if max_dirs is None else max_dirs
    keep_dirs = ancestor_dirs_within(repo_root, (active_root,))
    if has_compose_file(
        repo_root,
        keep_dirs=keep_dirs,
        max_dirs=effective_max_dirs,
    ):
        return True

    non_agent_dirs = SKIP_DIRS | TEST_DOC_DIRS | EXAMPLE_DIRS
    queue: deque[tuple[Path, int]] = deque([(repo_root, 0)])
    visited = 0
    while queue:
        if visited >= effective_max_dirs:
            return True
        folder, depth = queue.popleft()
        visited += 1

        if folder != active_root:
            pyproject = folder / "pyproject.toml"
            defines_pkg = False
            if pyproject.is_file() and not pyproject.is_symlink():
                doc = _pyproject_document(pyproject)
                defines_pkg = _pyproject_defines_package(doc)
                if defines_pkg and _pyproject_admits_native_python(doc) is not False:
                    return True
            if not defines_pkg and any(
                not marker.is_symlink()
                for marker in _python_markers(folder)
                if marker.name != "pyproject.toml"
            ):
                return True

        if depth < max_depth:
            for child in sorted(_unignored_folders(folder)):
                if (
                    child.name.lower() in non_agent_dirs
                    and not active_root.is_relative_to(child)
                ):
                    continue
                queue.append((child, depth + 1))

    return False


def repo_admits_shipped_python(
    repo_root: Path,
    agent_root: Path | str | None = None,
) -> bool | None:
    """Return whether ``repo_root`` (targeting ``agent_root``) admits any shipped Python
    or has a runnable escape hatch (Compose file or another compatible Python package).

    Returns ``True`` when the active package's ``pyproject.toml`` admits at least one
    shipped Python or the repository has an escape hatch, ``False`` when the active
    package excludes every shipped Python and no escape hatch exists, and ``None`` when
    no constraining Python metadata or escape hatch is declared.
    """
    try:
        resolved_repo = Path(repo_root).resolve()
    except OSError:
        return None
    if not resolved_repo.is_dir():
        return None
    if agent_root is None:
        resolved_agent = resolved_repo
    elif isinstance(agent_root, str):
        cleaned = agent_root.strip().strip("/")
        try:
            resolved_agent = (
                resolved_repo
                if cleaned in ("", ".")
                else (resolved_repo / cleaned).resolve()
            )
        except OSError:
            return None
    else:
        try:
            resolved_agent = agent_root.resolve()
        except OSError:
            return None
    if not resolved_agent.is_relative_to(resolved_repo):
        return None

    admits_native = _pyproject_admits_native_python(
        _pyproject_document(resolved_agent / "pyproject.toml")
    )
    if admits_native is True:
        return True
    if _source_has_python_escape_hatch(resolved_repo, resolved_agent):
        return True
    return admits_native


def _uv_environment_filter(
    document: dict[str, Any],
) -> tuple[object, Callable[[str], bool]]:
    """Return ``(raw_environments, supported)`` from ``[tool.uv].environments``."""
    from packaging.markers import InvalidMarker, Marker

    tool = document.get("tool")
    uv_cfg = tool.get("uv") if isinstance(tool, dict) else None
    environments = uv_cfg.get("environments", []) if isinstance(uv_cfg, dict) else []
    # shortcut: uv validates platform and patch markers until selection models the target environment.
    python_only = isinstance(environments, list) and all(
        isinstance(item, str)
        and set(re.findall(r"[A-Za-z_]\w*", item))
        <= {"python_version", "and", "or", "in", "not"}
        for item in environments
    )
    try:
        markers = [Marker(item) for item in environments] if python_only else []
    except InvalidMarker:
        markers = []

    def supported(version: str) -> bool:
        return not markers or any(
            marker.evaluate({"python_version": ".".join(version.split(".")[:2])})
            for marker in markers
        )

    return environments, supported


_POETRY_CARET_TILDE_RE = re.compile(r"^([~^])(\d+)(?:\.(\d+))?(?:\.(\d+))?$")
_POETRY_BARE_VERSION_RE = re.compile(r"^\d+(?:\.\d+){1,2}$")
_POETRY_WILDCARD_VERSION_RE = re.compile(r"^\d+(?:\.\d+)*\.\*$")
_PEP440_OPERATOR_PREFIXES = ("===", "~=", "==", "!=", ">=", "<=", ">", "<")


def _poetry_python_specifier(document: dict[str, Any]) -> SpecifierSet | None:
    """Translate a simple ``[tool.poetry.dependencies].python`` string to a PEP 440 ``SpecifierSet``.

    Returns ``None`` (failing open) when absent, unconstrained (``*``), structured as a table/list,
    or using complex Poetry expressions such as ``||`` unions or pre-release tags.
    """
    from packaging.specifiers import InvalidSpecifier, SpecifierSet

    tool = document.get("tool")
    poetry = tool.get("poetry") if isinstance(tool, dict) else None
    deps = poetry.get("dependencies") if isinstance(poetry, dict) else None
    raw = deps.get("python") if isinstance(deps, dict) else None
    if not isinstance(raw, str):
        return None
    spec_text = raw.strip()
    if not spec_text or spec_text == "*" or "||" in spec_text:
        return None
    translated: list[str] = []
    for raw_part in spec_text.split(","):
        part = raw_part.strip()
        if not part:
            return None
        if part == "*":
            continue
        if part.startswith(_PEP440_OPERATOR_PREFIXES):
            translated.append(part)
            continue
        if match := _POETRY_CARET_TILDE_RE.fullmatch(part):
            op, major_s, minor_s, patch_s = match.groups()
            major = int(major_s)
            minor = int(minor_s) if minor_s is not None else None
            patch = int(patch_s) if patch_s is not None else None
            lower = f"{major}.{minor or 0}.{patch or 0}"
            if op == "^":
                if major > 0 or minor is None:
                    upper = f"{major + 1}.0.0"
                elif minor > 0 or patch is None:
                    upper = f"0.{minor + 1}.0"
                else:
                    upper = f"0.0.{patch + 1}"
            else:
                upper = (
                    f"{major + 1}.0.0"
                    if minor is None
                    else f"{major}.{minor + 1}.0"
                )
            translated.append(f">={lower},<{upper}")
            continue
        if _POETRY_WILDCARD_VERSION_RE.fullmatch(part) or _POETRY_BARE_VERSION_RE.fullmatch(
            part
        ):
            translated.append(f"=={part}")
            continue
        return None
    if not translated:
        return None
    try:
        return SpecifierSet(",".join(translated))
    except InvalidSpecifier:
        return None


def _pyproject_admits_native_python(document: dict[str, Any]) -> bool | None:
    """Return whether ``pyproject.toml`` Python constraints admit any shipped interpreter.

    Returns ``False`` when ``project.requires-python``, ``[tool.poetry.dependencies].python``,
    and/or Python-only ``[tool.uv].environments`` exclude every minor in ``_NATIVE_PYTHONS``,
    ``True`` when those project constraints are present and admit at least one shipped minor,
    or ``None`` when no constraining Python metadata is declared or the constraint cannot be
    parsed unambiguously.
    """
    from packaging.specifiers import InvalidSpecifier, SpecifierSet

    project_table = document.get("project")
    requires = (
        str(project_table.get("requires-python", "") or "").strip()
        if isinstance(project_table, dict)
        else ""
    )
    environments, supported = _uv_environment_filter(document)
    if not any(supported(candidate) for candidate in _NATIVE_PYTHONS):
        return False
    if requires:
        try:
            project = SpecifierSet(requires)
        except InvalidSpecifier:
            return None
        return any(
            specifier_admits_minor(candidate, project) and supported(candidate)
            for candidate in _NATIVE_PYTHONS
        )
    poetry_spec = _poetry_python_specifier(document)
    if poetry_spec is not None:
        return any(
            specifier_admits_minor(candidate, poetry_spec) and supported(candidate)
            for candidate in _NATIVE_PYTHONS
        )
    if environments and not all(
        supported(candidate)
        for candidate in ("3.8", "3.9", "3.10", "3.11", "3.12", "3.13", "3.14", "3.15")
    ):
        return True
    return None


def _native_python_minor(
    declared: str,
    project: SpecifierSet,
    supported: Callable[[str], bool],
) -> str:
    """Normalize exact native patch pins to their shipped minor and substitute
    unprovisioned minors with a preinstalled native Python when admitted."""
    from packaging.version import Version

    if not re.fullmatch(r"3\.\d+(?:\.\d+)?", declared):
        return declared
    minor = ".".join(declared.split(".")[:2])
    if minor in _NATIVE_PYTHONS:
        if (
            declared.count(".") >= 2
            and Version(declared) in project
            and supported(minor)
        ):
            return minor
        return declared
    minor_allowed = (
        Version(declared) in project
        if declared.count(".") >= 2
        else _minor_in_specifier(declared, project)
    )
    if not minor_allowed:
        return declared
    return next(
        (
            v
            for v in _NATIVE_PYTHONS
            if _minor_in_specifier(v, project) and supported(v)
        ),
        declared,
    )


def _python_language_version(
    root: Path,
    configured: str,
    *,
    interpreter_selector: bool = False,
    override: str | None = None,
    source_root: Path | None = None,
) -> str:
    """Choose an image version or a native interpreter constraint.

    ``>=3.10`` is a compatibility floor, not an instruction to use 3.10. Selecting the first
    number from it makes otherwise reproducible projects fail as transitive dependencies retire
    old interpreter wheels. Exact patch values remain exact; native minor selectors let uv
    resolve a compatible patch. Image ranges prefer the harness' stable default.
    """
    from packaging.specifiers import InvalidSpecifier, SpecifierSet
    from packaging.version import Version

    if override is None:
        from .input_requests import active_input_policy

        policy = active_input_policy()
        if policy is not None:
            override = policy.python_version_override()

    if isinstance(override, str) and override in _NATIVE_PYTHONS:
        return override

    declared = configured.strip()
    # Older kits saved README wording such as "3.10+" as runtime.version; it names a floor.
    if legacy := re.fullmatch(r"(3\.\d+(?:\.\d+)?)\s*\+", declared):
        declared = f">={legacy.group(1)}"
    document = _pyproject_document(root / "pyproject.toml")
    project_table = document.get("project")
    requires = (
        str(project_table.get("requires-python", "") or "").strip()
        if isinstance(project_table, dict)
        else ""
    )
    environments, supported = _uv_environment_filter(document)
    hosted_native = interpreter_selector and is_hosted_sandbox_execution()
    try:
        project = SpecifierSet(requires)
        if interpreter_selector:
            declared = _native_python_minor(declared, project, supported)
        if (
            re.fullmatch(r"3\.\d+", declared)
            and supported(declared)
            and (not interpreter_selector or specifier_admits_minor(declared, project))
            and (not hosted_native or declared in _NATIVE_PYTHONS)
        ):
            if interpreter_selector:
                return str(SpecifierSet(f"=={declared}.*,{requires}".rstrip(",")))
            # Image tags select a moving patch; installation validates Requires-Python.
            return declared
        if declared and not any(marker in declared for marker in "<>=!~,*"):
            if (
                re.fullmatch(r"3\.\d+(?:\.\d+)?", declared)
                and Version(declared) in project
                and supported(declared)
                and (
                    not hosted_native
                    or ".".join(declared.split(".")[:2]) in _NATIVE_PYTHONS
                )
            ):
                return declared
        else:
            specifier = SpecifierSet(declared)
            candidates = (
                _NATIVE_PYTHONS
                if interpreter_selector
                else ("3.12", "3.13", "3.11", "3.10", "3.14", "3.9")
            )
            for candidate in candidates:
                if (
                    Version(candidate) in specifier
                    and Version(candidate) in project
                    and supported(candidate)
                ):
                    return candidate
    except (InvalidSpecifier, ValueError):
        pass
    source_pin = ""
    pin_path = root / ".python-version"
    if pin_path.is_file() and pin_path.resolve().is_relative_to(root.resolve()):
        pin = pin_path.read_text(encoding="utf-8", errors="replace").strip()
        if re.fullmatch(r"3\.\d+(?:\.\d+)?", pin):
            source_pin = f"; source .python-version: {pin}"
    reason: FailureReason | None = None
    if hosted_native:
        if (
            repo_admits_shipped_python(
                source_root if source_root is not None else root, root
            )
            is False
        ):
            evidence: tuple[DiagnosticLocation, ...] = ()
            pyproject_path = root / "pyproject.toml"
            if pyproject_path.is_file() and (requires or environments):
                token = "requires-python" if requires else "environments"
                line = find_pyproject_line(pyproject_path, token) or 1
                evidence = (DiagnosticLocation(source_path="pyproject.toml", line=line),)
            reason = FailureReason(
                code=ReasonCode.PYTHON_VERSION_UNSUPPORTED,
                owner=RepairOwner.SOURCE,
                evidence=evidence,
                evaluated_python_refusal=True,
            )
    else:
        evidence = ()
        pyproject_path = root / "pyproject.toml"
        if requires and pyproject_path.is_file():
            line = find_pyproject_line(pyproject_path, "requires-python") or 1
            evidence = (DiagnosticLocation(source_path="pyproject.toml", line=line),)
        reason = FailureReason(
            code=ReasonCode.PYTHON_VERSION_UNSUPPORTED,
            owner=RepairOwner.SOURCE,
            evidence=evidence,
        )
    raise GeneratedRuntimeError(
        f"generated_runtime_python_version_unsupported: {configured.strip() or requires}"
        f" (project requires-python: {requires or 'unspecified'}; uv environments: {environments}{source_pin})",
        reason=reason,
    )


def _python_install(
    root: Path,
    runtime: Any | None,
    command: list[str],
    *,
    input_policy: Any | None = None,
) -> tuple[str, str, list[str], list[str]]:
    selection = _python_extras(root, runtime, command, input_policy=input_policy)
    extras = list(selection.names)
    uv_extras = selection.uv_arguments
    uv_script_project = _uv_script_project(root / "pyproject.toml")
    if root.joinpath("uv.lock").is_file() and root.joinpath("pyproject.toml").is_file():
        return (
            "uv.lock",
            "uv-frozen",
            [
                "RUN pip install --no-cache-dir uv==0.8.13",
                "RUN " + shlex.join(["uv", "sync", "--frozen", *uv_extras]),
                'ENV PATH="/app/.venv/bin:$PATH"',
            ],
            extras,
        )
    if root.joinpath("requirements.txt").is_file():
        if selection.all_packages:
            raise GeneratedRuntimeError("generated_runtime_workspace_extras_require_uv")
        if extras and uv_script_project:
            raise GeneratedRuntimeError(
                "generated_runtime_pip_extras_require_installable_project"
            )
        target = ".[" + ",".join(extras) + "]" if extras else None
        return (
            "requirements.txt",
            "pip-requirements",
            [
                "RUN "
                + shlex.join(
                    [
                        "pip",
                        "install",
                        "--no-cache-dir",
                        "-r",
                        "requirements.txt",
                        *([target] if target else []),
                    ]
                )
            ],
            extras,
        )
    if uv_script_project or selection.all_packages:
        install = [
            "RUN pip install --no-cache-dir uv==0.8.13",
            "RUN " + shlex.join(["uv", "sync", "--no-cache", *uv_extras]),
            'ENV PATH="/app/.venv/bin:$PATH"',
        ]
        if _needs_livekit_model_download(root / "pyproject.toml"):
            install.append("RUN python -m livekit.agents download-files")
        return (
            "pyproject.toml",
            "uv-script-project-unlocked",
            install,
            extras,
        )
    if (
        root.joinpath("poetry.lock").is_file()
        and root.joinpath("pyproject.toml").is_file()
    ):
        return (
            "poetry.lock",
            "poetry-locked",
            [
                "RUN pip install --no-cache-dir poetry==2.1.3",
                "RUN poetry config virtualenvs.create false && "
                + shlex.join(
                    [
                        "poetry",
                        "install",
                        "--only",
                        "main",
                        "--no-interaction",
                        *(["--extras", " ".join(extras)] if extras else []),
                    ]
                ),
            ],
            extras,
        )
    if _pyproject_is_installable(root / "pyproject.toml"):
        target = ".[" + ",".join(extras) + "]" if extras else "."
        return (
            "pyproject.toml",
            "pip-project",
            ["RUN " + shlex.join(["pip", "install", "--no-cache-dir", target])],
            extras,
        )
    if root.joinpath("setup.py").is_file() or root.joinpath("setup.cfg").is_file():
        manifest = "setup.py" if root.joinpath("setup.py").is_file() else "setup.cfg"
        return (
            manifest,
            "pip-setup-project-unlocked",
            ["RUN pip install --no-cache-dir ."],
            [],
        )
    if root.joinpath("Pipfile").is_file() or root.joinpath("Pipfile.lock").is_file():
        manifest = "Pipfile" if root.joinpath("Pipfile").is_file() else "Pipfile.lock"
        raise GeneratedRuntimeError(
            f"generated_runtime_python_dependencies_unsupported: {manifest} is not supported",
            reason=FailureReason(
                code=ReasonCode.RUNTIME_LANGUAGE_UNSUPPORTED,
                owner=RepairOwner.UNSUPPORTED,
            ),
        )
    raise GeneratedRuntimeError("generated_runtime_python_dependencies_unsupported")


def _pyproject_document(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    if sys.version_info >= (3, 11):
        try:
            import tomllib

            value = tomllib.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
    else:
        value = _toml_document_py310(path)
    return value if isinstance(value, dict) else {}


def _pyproject_supports_uv_sync(path: Path) -> bool:
    doc = _pyproject_document(path)
    if not doc:
        return False
    if isinstance(doc.get("project"), dict):
        return True
    tool = doc.get("tool")
    if isinstance(tool, dict):
        uv_cfg = tool.get("uv")
        if isinstance(uv_cfg, dict) and "workspace" in uv_cfg:
            return True
    return False


def _pyproject_is_poetry_only(path: Path) -> bool:
    doc = _pyproject_document(path)
    if not doc or isinstance(doc.get("project"), dict):
        return False
    tool = doc.get("tool")
    return isinstance(tool, dict) and isinstance(tool.get("poetry"), dict)


def _pyproject_is_installable(path: Path) -> bool:
    if _pyproject_supports_uv_sync(path) or _pyproject_is_poetry_only(path):
        return True
    doc = _pyproject_document(path)
    return isinstance(doc.get("build-system"), dict)


def _toml_document_py310(path: Path) -> Any:
    """``path`` parsed on Python 3.10, or None where Python 3.11+ reads nothing.

    Loading the reader stays inside the same exception boundary as reading the file, as it does
    on 3.11+. Only a missing reader is reported on its own: 3.10 has no stdlib TOML parser.
    """
    try:
        from ._toml import tomllib
    except (OSError, ValueError):
        return None
    if tomllib is None:
        raise GeneratedRuntimeError("Install tomli on Python 3.10 to read pyproject.toml")
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _uv_script_project(path: Path) -> bool:
    uv = _pyproject_document(path).get("tool", {}).get("uv", {})
    return isinstance(uv, dict) and uv.get("package") is False


def _needs_livekit_model_download(path: Path) -> bool:
    dependencies = _pyproject_document(path).get("project", {}).get("dependencies", [])
    if not isinstance(dependencies, list):
        return False
    normalized = [str(value).lower().replace("_", "-") for value in dependencies]
    return any(value.startswith("livekit-agents") for value in normalized) and any(
        value.startswith(("livekit-plugins-silero", "livekit-plugins-turn-detector"))
        for value in normalized
    )


def python_workspace_members(root: Path) -> set[Path]:
    document = _pyproject_document(root / "pyproject.toml")
    workspace = document.get("tool", {}).get("uv", {}).get("workspace", {})
    members: set[Path] = set()
    excluded: set[Path] = set()
    for key, paths in (("members", members), ("exclude", excluded)):
        for pattern in workspace.get(key, []):
            relative = Path(pattern)
            if relative.is_absolute() or ".." in relative.parts:
                raise GeneratedRuntimeError("generated_runtime_workspace_path_invalid")
            if pattern and not relative.parts:
                continue
            for path in root.glob(pattern):
                resolved = path.resolve()
                if not resolved.is_relative_to(root.resolve()):
                    raise GeneratedRuntimeError(
                        "generated_runtime_workspace_path_invalid"
                    )
                if resolved != root.resolve():
                    paths.add(resolved)
    return members - excluded


def python_workspace_root(source: Path, component: Path) -> Path:
    source, component = source.resolve(), component.resolve()
    if not component.is_relative_to(source):
        raise GeneratedRuntimeError("generated_runtime_workspace_path_invalid")
    for ancestor in component.parents:
        if not ancestor.is_relative_to(source):
            break
        if component in python_workspace_members(ancestor):
            return ancestor
    return component


_INLINE_REQ_COMMENT = re.compile(r"(?:^|\s)#.*$")
_UV_INLINE_REQ_COMMENT = re.compile(r"(?:^|[ \t])#.*$")
_STRICT_INCLUDE_PATH_RE = re.compile(r"[A-Za-z0-9._/-]+", re.ASCII)
_STRICT_INCLUDE_DIRECTIVE_RE = re.compile(
    r"(?:--requirement|--constraint|-r|-c)(?:=|[ \t]+)(.+)",
    re.ASCII,
)
_LineT = TypeVar("_LineT")
_REMOTE_URL_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://")
_VCS_PREFIXES = ("git+", "hg+", "svn+", "bzr+")
_TRAILING_EXTRAS = re.compile(r"\[[^\]]*\]$")
_TRAILING_REQ_OPTION = re.compile(r"\s+(?:--[A-Za-z]|-C(?:\s|=|$)).*$")
_MAX_REQUIREMENTS_DEPTH = 16
_MAX_REQUIREMENTS_FILES = 100
_MAX_REQUIREMENTS_FILE_BYTES = 1024 * 1024
_PATH_OPTION_FLAGS: tuple[tuple[str | None, str, str], ...] = (
    ("-e", "--editable", "requirement"),
    ("-r", "--requirement", "include"),
    ("-c", "--constraint", "include"),
    ("-f", "--find-links", "find_links"),
    ("-i", "--index-url", "index"),
    (None, "--pypi-url", "index"),
    (None, "--extra-index-url", "index"),
)
_OTHER_VALUE_OPTIONS = frozenset(
    {
        "--no-binary",
        "--only-binary",
        "--trusted-host",
        "--use-feature",
        "--hash",
        "-C",
        "--config-settings",
        "--global-option",
        "--install-option",
    }
)


def _strip_matching_quotes(token: str) -> str:
    if len(token) >= 2 and token[0] == token[-1] and token[0] in {"'", '"'}:
        return token[1:-1]
    return token


def _requirements_logical_lines(text: str) -> list[str]:
    """Join backslash line continuations and strip comments as pip does."""
    joined: list[str] = []
    pending = ""
    for raw in text.splitlines():
        if raw.lstrip().startswith("#"):
            if pending:
                cleaned = _INLINE_REQ_COMMENT.sub("", pending + " " + raw).strip()
                pending = ""
                if cleaned:
                    joined.append(cleaned)
            continue
        if raw.endswith("\\"):
            pending += raw[:-1]
            continue
        line = pending + raw
        pending = ""
        cleaned = _INLINE_REQ_COMMENT.sub("", line).strip()
        if cleaned:
            joined.append(cleaned)
    if pending:
        cleaned = _INLINE_REQ_COMMENT.sub("", pending).strip()
        if cleaned:
            joined.append(cleaned)
    return joined


def _uv_requirements_logical_lines(text: str) -> list[tuple[str, bool]]:
    """Parse physical lines as uv does, returning ``(line, had_continuation)`` pairs."""
    if re.search(r"\r(?!\n)", text):
        raise GeneratedRuntimeError("generated_runtime_requirements_entry_unsupported")
    joined: list[tuple[str, bool]] = []
    pending = ""
    pending_continued = False
    raw_lines = re.split(r"\r?\n", text)
    last_index = len(raw_lines) - 1
    for idx, raw in enumerate(raw_lines):
        uncommented = _UV_INLINE_REQ_COMMENT.sub("", raw)
        if not uncommented.strip(" \t"):
            if pending:
                cleaned = pending.strip(" \t")
                if cleaned:
                    joined.append((cleaned, pending_continued))
                pending = ""
            pending_continued = False
            continue
        if idx < last_index and uncommented.endswith("\\"):
            prefix = uncommented[:-1]
            if prefix and prefix[-1] not in (" ", "\t"):
                prefix += " "
            pending += prefix
            pending_continued = True
            continue
        line = pending + uncommented
        had_continuation = pending_continued
        pending = ""
        pending_continued = False
        cleaned = line.strip(" \t")
        if cleaned:
            joined.append((cleaned, had_continuation))
    if pending:
        cleaned = pending.strip(" \t")
        if cleaned:
            joined.append((cleaned, pending_continued))
    return joined


def _walk_requirements_graph(
    roots: Sequence[Path],
    *,
    resolve_file: Callable[[Path], tuple[Path, Path] | None],
    on_line: Callable[[Path, Path, _LineT], list[Path]],
    line_reader: Callable[[str], Sequence[_LineT]],
    allow_cycles: bool = False,
) -> None:
    """Walk a requirements.txt include graph with shared limits, cycle handling, and line parsing."""
    visited: set[Path] = set()
    active: set[Path] = set()

    def visit(ref: Path, depth: int) -> None:
        if depth > _MAX_REQUIREMENTS_DEPTH:
            raise GeneratedRuntimeError("generated_runtime_requirements_limit")
        resolved = resolve_file(ref)
        if resolved is None:
            return
        key, disk_path = resolved
        if key in active:
            if not allow_cycles:
                raise GeneratedRuntimeError("generated_runtime_requirements_cycle")
            return
        if key in visited:
            return
        if (
            len(visited) >= _MAX_REQUIREMENTS_FILES
            or disk_path.stat().st_size > _MAX_REQUIREMENTS_FILE_BYTES
        ):
            raise GeneratedRuntimeError("generated_runtime_requirements_limit")
        visited.add(key)
        active.add(key)
        try:
            text = disk_path.read_bytes().decode("utf-8", errors="replace")
            for line in line_reader(text):
                for child in on_line(ref, key, line):
                    visit(child, depth + 1)
        finally:
            active.remove(key)

    for root_ref in roots:
        visit(root_ref, 0)


def _split_requirement_tokens(line: str) -> list[str]:
    # Normalize Windows path separators (preserving POSIX `\ ` space escapes) so POSIX
    # shlex keeps `--flag='a b.txt'` intact without stripping Windows backslashes.
    normalized = re.sub(r"\\(?! )", "/", line)
    try:
        return shlex.split(normalized, posix=True)
    except ValueError:
        try:
            return shlex.split(normalized, posix=False)
        except ValueError:
            return normalized.split()


def _match_path_option_flag(
    parts: list[str], index: int
) -> tuple[str, str | None, int] | None:
    """Match a ``-e``/``-r``/``-c``/``-f``/``-i`` (or long) option at ``parts[index]``."""
    token = parts[index]
    for short, long_opt, kind in _PATH_OPTION_FLAGS:
        if token == long_opt or (short is not None and token == short):
            value = (
                _strip_matching_quotes(parts[index + 1])
                if index + 1 < len(parts)
                else None
            )
            return kind, (value or None), index + 2
        if token.startswith(f"{long_opt}="):
            value = _strip_matching_quotes(token.partition("=")[2])
            return kind, (value or None), index + 1
        if (
            short is not None
            and token.startswith(short)
            and not token.startswith("--")
            and len(token) > len(short)
        ):
            raw = (
                token[len(short) + 1 :]
                if token.startswith(f"{short}=")
                else token[len(short) :]
            )
            value = _strip_matching_quotes(raw)
            return kind, (value or None), index + 1
    return None


def _requirement_directives(line: str) -> list[tuple[str, str]]:
    """Extract ``(kind, token)`` path/URL directives from one logical requirements.txt line.

    ``kind`` is one of ``"include"`` (``-r``/``-c``), ``"find_links"`` (``-f``), or
    ``"requirement"`` (``-e``, bare local path, ``file:`` URI, or PEP 508 direct URL).
    """
    parts = _split_requirement_tokens(line)
    if not parts:
        return []
    head = _strip_matching_quotes(parts[0])
    if parts[0].startswith("-"):
        directives: list[tuple[str, str]] = []
        index = 0
        while index < len(parts):
            matched = _match_path_option_flag(parts, index)
            if matched is not None:
                kind, value, index = matched
                if value:
                    directives.append((kind, value))
                continue
            if parts[index] in _OTHER_VALUE_OPTIONS:
                index += 2
            else:
                index += 1
        return directives
    if head.startswith((".", "/")) or head.lower().startswith("file:"):
        return [("requirement", head)]
    cleaned = _TRAILING_REQ_OPTION.sub("", line).strip()
    try:
        req = Requirement(cleaned)
    except InvalidRequirement:
        if "/" in head or "\\" in head or (len(head) >= 2 and head[1] == ":"):
            return [("requirement", head)]
        return []
    return [("requirement", req.url)] if req.url else []


def _single_include_directive(line: str, *, continued: bool = False) -> str | None:
    """Return a safe local path when ``line`` is a single-line ``-r``/``-c`` include."""
    if continued:
        return None
    matched = _STRICT_INCLUDE_DIRECTIVE_RE.fullmatch(line)
    if matched is None:
        return None
    value = matched.group(1)
    if (
        not _STRICT_INCLUDE_PATH_RE.fullmatch(value)
        or value.startswith("/")
        or value.endswith("/")
        or "//" in value
    ):
        return None
    return value


def python_requirements_root(source: Path, component: Path) -> Path:
    """Common ancestor inside ``source`` needed when ``component/requirements.txt`` (or its
    nested ``-r``/``-c`` includes) references parent or sibling paths (e.g. ``-e ../../..``,
    ``pkg @ file://../../../``, ``-r ../../common.txt``, or ``-f ../../wheels``).

    Supplemental ``runtime.requirements_files`` are validated by
    ``select_python_requirements`` to stay strictly inside ``component`` (admitting
    only allowlisted public HTTPS ``--index-url`` / ``--extra-index-url`` / ``-i``
    directives, never direct URL requirements or editable installs), so only
    ``component/requirements.txt`` and its include graph can require widening.

    Rejects absolute local paths, non-relative ``file://`` host authorities, missing nested
    ``-r``/``-c`` includes, paths escaping ``source``, oversized requirements files, and
    symlinks resolving outside ``source``; widens to include resolved in-repo symlink targets
    so staging succeeds. Returns ``component`` unchanged when no requirement points outside
    ``component``.
    """
    # shortcut: widens to the whole common ancestor directory rather than pruning unreferenced
    # sibling directories; safe because normal staging checks and exclusions still apply.
    source, component = source.resolve(), component.resolve()
    if not component.is_relative_to(source):
        raise GeneratedRuntimeError("generated_runtime_workspace_path_invalid")
    root_req = component / "requirements.txt"
    if not root_req.is_file():
        return component

    root = component

    def _validate_target(base: Path, rel: str) -> tuple[Path, Path]:
        current = base
        for part in Path(rel).parts:
            if part in {"", "."}:
                continue
            if part == "..":
                # Resolve symlinked segments before stepping up, matching OS/pip/uv traversal.
                try:
                    current = current.resolve()
                except (OSError, RuntimeError) as exc:
                    raise GeneratedRuntimeError(
                        f"generated_runtime_requirements_path_invalid: {rel}"
                    ) from exc
                if not current.is_relative_to(source):
                    raise GeneratedRuntimeError(
                        f"generated_runtime_requirements_path_invalid: {rel}"
                    )
                current = current.parent
                if not current.is_relative_to(source):
                    raise GeneratedRuntimeError(
                        f"generated_runtime_requirements_path_invalid: {rel}"
                    )
            else:
                current = current / part
        target = Path(os.path.normpath(str(current)))
        if not target.is_relative_to(source):
            raise GeneratedRuntimeError(
                f"generated_runtime_requirements_path_invalid: {rel}"
            )
        try:
            resolved = target.resolve()
        except (OSError, RuntimeError) as exc:
            raise GeneratedRuntimeError(
                f"generated_runtime_requirements_path_invalid: {rel}"
            ) from exc
        if not resolved.is_relative_to(source):
            raise GeneratedRuntimeError(
                f"generated_runtime_requirements_path_invalid: {rel}"
            )
        return target, resolved

    def _widen(target: Path, resolved: Path) -> None:
        nonlocal root
        if target.is_relative_to(root) and resolved.is_relative_to(root):
            return
        root = Path(os.path.commonpath([str(root), str(target), str(resolved)]))

    def _resolve_req_file(req_file: Path) -> tuple[Path, Path] | None:
        try:
            resolved_req = req_file.resolve()
        except (OSError, RuntimeError) as exc:
            raise GeneratedRuntimeError(
                f"generated_runtime_requirements_path_invalid: {req_file.name}"
            ) from exc
        if not resolved_req.is_relative_to(source) or not resolved_req.is_file():
            raise GeneratedRuntimeError(
                f"generated_runtime_requirements_path_invalid: {req_file.name}"
            )
        _widen(req_file, resolved_req)
        return resolved_req, resolved_req

    def _handle_line(req_file: Path, _key: Path, line: str) -> list[Path]:
        includes: list[Path] = []
        for kind, token in _requirement_directives(line):
            bare = token.split("#", 1)[0].strip()
            if not bare:
                continue
            lower = bare.lower()
            if lower.startswith("file:"):
                rest = bare[5:]
                if rest.startswith("//"):
                    # Match uv's relative `file://../../../` URIs while rejecting absolute
                    # paths (`file:///...`) and host authorities (`file://host/...`).
                    unquoted = urllib.parse.unquote(rest.removeprefix("//"))
                    if "\x00" in unquoted:
                        raise GeneratedRuntimeError(
                            f"generated_runtime_requirements_path_invalid: {token}"
                        )
                    first_segment = unquoted.replace("\\", "/").split("/", 1)[0]
                    if first_segment not in {".", ".."}:
                        if kind in {"find_links", "index"}:
                            # Absolute index/find-links paths are never staged and pip
                            # ignores missing ones; skip without widening or failing.
                            continue
                        raise GeneratedRuntimeError(
                            f"generated_runtime_requirements_path_invalid: {token}"
                        )
                    rel = unquoted
                else:
                    rel = urllib.parse.unquote(rest)
            elif _REMOTE_URL_SCHEME.match(bare) or lower.startswith(_VCS_PREFIXES):
                continue
            else:
                rel = _TRAILING_EXTRAS.sub("", bare) if kind == "requirement" else bare
            rel = rel.replace("\\", "/")
            if not rel or "\x00" in rel:
                raise GeneratedRuntimeError(
                    f"generated_runtime_requirements_path_invalid: {token}"
                )
            if (
                os.path.isabs(rel)
                or rel.startswith("/")
                or (len(rel) >= 2 and rel[1] == ":")
            ):
                if kind in {"find_links", "index"}:
                    continue
                raise GeneratedRuntimeError(
                    f"generated_runtime_requirements_path_invalid: {token}"
                )
            if kind == "include":
                # pip and uv resolve nested -r/-c paths relative to the including file.
                target, resolved = _validate_target(req_file.parent, rel)
                if not resolved.is_file():
                    raise GeneratedRuntimeError(
                        f"generated_runtime_requirements_path_invalid: {rel}"
                    )
                _widen(target, resolved)
                includes.append(target)
            elif kind == "find_links":
                # pip resolves -f relative to the including file if that path exists, else CWD.
                if req_file.parent != component:
                    candidate = Path(
                        os.path.normpath(os.path.join(str(req_file.parent), rel))
                    )
                    if candidate.is_relative_to(source) and (
                        candidate.exists() or candidate.is_symlink()
                    ):
                        target, resolved = _validate_target(req_file.parent, rel)
                    else:
                        target, resolved = _validate_target(component, rel)
                else:
                    target, resolved = _validate_target(component, rel)
                _widen(target, resolved)
            else:
                # pip and uv resolve requirement and index paths relative to CWD.
                target, resolved = _validate_target(component, rel)
                _widen(target, resolved)
        return includes

    _walk_requirements_graph(
        [root_req],
        resolve_file=_resolve_req_file,
        on_line=_handle_line,
        line_reader=_requirements_logical_lines,
        allow_cycles=True,
    )
    return root


def _dependency_groups(document: dict[str, Any]) -> list[str]:
    """The dependency groups a pyproject declares (PEP 735, and uv's older `dev-dependencies` as `dev`)."""
    groups = document.get("dependency-groups")
    names = [str(name) for name in groups] if isinstance(groups, dict) else []
    if (document.get("tool", {}).get("uv", {}) or {}).get("dev-dependencies"):
        names.append("dev")
    return names


def select_python_extras(
    root: Path,
    requested: list[str],
    *,
    target: Path | None = None,
    required_owner: Path | None = None,
    context_excludes: tuple[str, ...] = (),
) -> PythonExtraSelection:
    """Resolve explicit extras in the selected project or unambiguous uv workspace members."""
    if not requested:
        return PythonExtraSelection()
    for name in requested:
        if not re.fullmatch(r"[A-Za-z0-9]+(?:[-_.][A-Za-z0-9]+)*", name):
            raise GeneratedRuntimeError(f"generated_runtime_extra_invalid: {name}")
    names = tuple(sorted({canonicalize_name(name) for name in requested}))
    document = _pyproject_document(root / "pyproject.toml")

    def declared(body: dict[str, Any]) -> set[str]:
        return {
            canonicalize_name(name)
            for name in body.get("project", {}).get("optional-dependencies", {})
        }

    root_names = declared(document)
    if required_owner is None and set(names) <= root_names:
        return PythonExtraSelection(names)
    owners = {name: [root] if name in root_names else [] for name in names}
    for member in sorted(python_workspace_members(root)):
        if _context_path_excluded(
            member.relative_to(root) / "pyproject.toml", context_excludes
        ):
            continue
        available = declared(_pyproject_document(member / "pyproject.toml"))
        for name in names:
            if name in available:
                owners[name].append(member)
    unknown = [name for name, projects in owners.items() if not projects]
    if unknown:
        groups = {
            canonicalize_name(group)
            for project in (root, *python_workspace_members(root))
            for group in _dependency_groups(_pyproject_document(project / "pyproject.toml"))
        }
        named = [name for name in unknown if name in groups]
        raise GeneratedRuntimeError(
            "generated_runtime_extra_unknown: "
            + ", ".join(unknown)
            + (
                f" ({', '.join(named)}: a dependency group, which the install command selects, such as "
                "`uv sync --group <name>` or `--dev`; leave it out of runtime.extras)"
                if named
                else ""
            )
        )
    ambiguous = [name for name, projects in owners.items() if len(projects) > 1]
    if ambiguous:
        raise GeneratedRuntimeError(
            "generated_runtime_extra_ambiguous: " + ", ".join(ambiguous)
        )
    if required_owner is not None and any(
        projects[0].resolve() != required_owner.resolve()
        for projects in owners.values()
    ):
        raise GeneratedRuntimeError("generated_runtime_extra_owner_mismatch")
    package_target = (target or root).resolve()
    return PythonExtraSelection(
        names,
        all_packages=any(
            projects[0].resolve() != package_target for projects in owners.values()
        ),
    )


# A framework's distribution, and the traceAI instrumentor that marks its agent and tool spans, pinned.
FRAMEWORK_INSTRUMENTORS = (
    ("openai-agents", "traceai-openai-agents==0.1.7"),
    ("langchain-core", "traceai-langchain==0.2.1"),
    ("crewai", "traceai-crewai==0.1.11"),
    ("google-adk", "traceai-google-adk==0.1.7"),
    ("autogen-agentchat", "traceai-autogen==0.2.1"),
    ("smolagents", "traceai-smolagents==0.1.6"),
    ("claude-agent-sdk", "traceai-claude-agent-sdk==0.1.1"),
    ("llama-index-core", "traceai-llamaindex==0.1.10"),
    ("pydantic-ai-slim", "traceai-pydantic-ai==0.1.0"),
    ("strands-agents", "traceai-strands==0.1.1"),
    # A model SDK's instrumentor, which measures an untraced agent's calls (simulation_measure).
    # One that does not fit the agent's pinned versions or its Python is skipped like the rest:
    # that skip is the preflight, and the agent's calls then read unmeasured.
    ("openai", "traceai-openai==0.1.15"),
    ("anthropic", "traceai-anthropic==0.1.14"),
    # A framework that makes its own spans through the OpenTelemetry API alone, as AutoGen Core
    # does, has them recorded only once the SDK is there, at the API's own version.
    ("opentelemetry-api", "opentelemetry-sdk"),
)
# Distributions that only mark how spans are made, not an agent framework of their own.
_NOT_FRAMEWORKS = frozenset({"opentelemetry-api"})
_FRAMEWORKS_READ_SECONDS = 20


def installed_frameworks(source: Path | None = None) -> dict[str, str]:
    """The agent framework distributions installed in the agent's environment, by version.

    Read from a virtual environment inside ``source`` when it has one, else from the ``python3`` the
    generated runtime installs the agent into. That interpreter also holds the harness's own
    dependencies, so from it only the frameworks the agent's dependency files name are counted.
    Anything unreadable reads as none: the certificate then records no frameworks rather than wrong
    ones.
    """
    wanted = {
        canonicalize_name(name)
        for name, _ in FRAMEWORK_INSTRUMENTORS
        if name not in _NOT_FRAMEWORKS
    }
    found: dict[str, str] = {}
    paths = (
        [
            str(path)
            for pattern in (".venv/lib/python*/site-packages", "*/.venv/lib/python*/site-packages")
            for path in sorted(source.glob(pattern))
        ]
        if source is not None and source.is_dir()
        else []
    )
    if paths:
        for distribution in importlib.metadata.distributions(path=paths):
            name = canonicalize_name(distribution.metadata["Name"] or "")
            if name in wanted:
                found.setdefault(name, distribution.version)
        return dict(sorted(found.items()))
    wanted = _declared(source, wanted)
    if not wanted:
        return {}
    # The interpreter's distributions as they name themselves; their names are compared here.
    script = (
        "import importlib.metadata as m, json\n"
        "print(json.dumps({d.metadata['Name']: d.version for d in m.distributions() if d.metadata['Name']}))\n"
    )
    try:
        completed = subprocess.run(
            ["python3", "-c", script],
            capture_output=True,
            text=True,
            timeout=_FRAMEWORKS_READ_SECONDS,
            check=False,
        )
        read = json.loads(completed.stdout or "{}") if completed.returncode == 0 else {}
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return {}
    if not isinstance(read, dict):
        return {}
    for name, version in read.items():
        if canonicalize_name(str(name)) in wanted and version:
            found.setdefault(canonicalize_name(str(name)), str(version))
    return dict(sorted(found.items()))


_DEPENDENCY_FILES = ("requirements*.txt", "pyproject.toml", "setup.py", "setup.cfg", "Pipfile")


def _declared(source: Path | None, wanted: set[str]) -> set[str]:
    """The frameworks of ``wanted`` that the dependency files at the top of ``source`` name."""
    if source is None or not source.is_dir():
        return set()
    text = ""
    for pattern in _DEPENDENCY_FILES:
        for path in sorted(source.glob(pattern)):
            try:
                text += path.read_text(encoding="utf-8", errors="replace")[:200_000].lower() + "\n"
            except OSError:
                continue
    named = {canonicalize_name(token) for token in re.findall(r"[a-z0-9][a-z0-9._-]*", text)}
    return wanted & named


# Half the build step's default limit, so a stalled index skips the instrumentors and never fails the build.
INSTRUMENTOR_INSTALL_SECONDS = 300


def uv_run_project(command: Sequence[str] | None) -> str:
    """The project a `uv run --project <dir>` command runs in, or "" for any other command."""
    parts = list(command or [])
    if parts[:2] == ["sh", "-c"] and len(parts) >= 3:
        # A fixed --port rewritten to the world's port runs as ``sh -c "<argv> --port $PORT"``.
        try:
            parts = shlex.split(parts[2])
        except ValueError:
            return ""
    if parts[:2] != ["uv", "run"]:
        return ""
    for index, part in enumerate(parts):
        if part == "--project" and index + 1 < len(parts):
            return parts[index + 1]
        if part.startswith("--project="):
            return part.split("=", 1)[1]
    return ""


def framework_instrumentation_command(project: str = "") -> list[str]:
    """Install the instrumentor of each agent framework the built environment holds.

    Runs after the source's own install, in its interpreter, with every installed version pinned,
    so the source's resolution never changes. An instrumentor that cannot be added in time is
    reported as a warning and skipped: that framework's calls are then unobserved, and the build
    still succeeds.
    """
    script = (
        "import importlib.metadata as m, re, shutil, subprocess, sys, tempfile, time\n"
        "n = lambda s: re.sub(r'[-_.]+', '-', s).lower()\n"
        "have = {n(d.metadata['Name']): d.version for d in m.distributions() if d.metadata['Name']}\n"
        f"want = [t if '==' in t else t + '==' + have[f] for f, t in {FRAMEWORK_INSTRUMENTORS!r} "
        "if f in have and t.split('==')[0] not in have]\n"
        "f = tempfile.NamedTemporaryFile(mode='w', suffix='.txt')\n"
        "f.write(''.join(k + '==' + v + '\\n' for k, v in have.items())); f.flush()\n"
        f"deadline = time.monotonic() + {INSTRUMENTOR_INSTALL_SECONDS}\n"
        "pip = ['uv', 'pip', 'install', '--python', sys.executable] if shutil.which('uv') else [sys.executable, '-m', 'pip', 'install']\n"
        "for t in want:\n"
        "    try:\n"
        "        failed = subprocess.run([*pip, '--constraint', f.name, t], timeout=max(1, deadline - time.monotonic())).returncode\n"
        "    except (OSError, subprocess.TimeoutExpired) as e:\n"
        "        failed = type(e).__name__\n"
        "    if failed: print('warning: framework instrumentor not installed, its calls go unobserved: ' + t, file=sys.stderr)\n"
    )
    # A `uv run --project <dir>` agent runs in <dir>'s own environment, which `uv run` creates at start: create it now so
    # the instrumentors land where the frameworks are; `uv run` keeps packages its lock does not name.
    venv = f"{project.rstrip('/')}/.venv" if project else ".venv"
    sync = (
        f"uv sync --project {shlex.quote(project)} || echo 'warning: uv sync failed; instrumentors go to python3' >&2; "
        if project
        else ""
    )
    return [
        "sh",
        "-c",
        sync
        + f"if [ -x {venv}/bin/python ]; then p={venv}/bin/python; else p=python3; fi; "
        '"$p" -c "$0" || echo "warning: framework instrumentors not installed" >&2',
        script,
    ]


def supplemental_requirements_command(
    interpreter: str, requirements: tuple[str, ...]
) -> list[str]:
    """Add dependencies without changing the source-selected project resolution."""
    script = (
        "import importlib.metadata as m, subprocess, sys, tempfile; "
        "f = tempfile.NamedTemporaryFile(mode='w', suffix='.txt'); "
        "f.write(''.join(d.metadata['Name'] + '==' + d.version + '\\n' "
        "for d in m.distributions())); f.flush(); "
        "result = subprocess.run(['uv', 'pip', 'install', '--python', sys.executable, "
        "'--constraint', f.name, *[a for p in sys.argv[1:] for a in ('--requirement', p)]]); "
        "f.close(); sys.exit(result.returncode)"
    )
    return [interpreter, "-c", script, *requirements]


def select_python_requirements(
    root: Path, requested: list[str], *, context_excludes: tuple[str, ...] = ()
) -> tuple[str, ...]:
    """Validate selected manifests and their local include graph before packaging."""
    root = root.resolve()

    def _resolve(relative: Path) -> tuple[Path, Path]:
        target = root / relative
        if (
            relative.is_absolute()
            or not relative.parts
            or not target.resolve().is_relative_to(root)
            or not target.is_file()
            or any(
                path.is_symlink()
                for path in (target, *target.parents)
                if path != root and path.is_relative_to(root)
            )
            or any(part in _IGNORED_DIRECTORIES for part in relative.parts)
            or _context_path_excluded(relative, context_excludes)
            or _sensitive_file(relative, target)
        ):
            raise GeneratedRuntimeError(
                f"generated_runtime_requirements_path_invalid: {relative}"
            )
        canonical = target.resolve().relative_to(root)
        if _context_path_excluded(canonical, context_excludes):
            raise GeneratedRuntimeError(
                f"generated_runtime_requirements_path_invalid: {canonical}"
            )
        return canonical, target

    def _handle_line(
        _ref: Path, canonical: Path, entry: tuple[str, bool]
    ) -> list[Path]:
        line, had_continuation = entry
        include = _single_include_directive(line, continued=had_continuation)
        if include is not None:
            return [canonical.parent / include]
        index_match = re.fullmatch(
            r"(?:--extra-index-url|--index-url|-i)(?:=|[ \t]+)(\S+)",
            line,
        )
        if index_match:
            if is_clean_https_index_url(index_match.group(1), kind="python"):
                return []
            raise GeneratedRuntimeError(
                f"generated_runtime_requirements_entry_unsupported: {canonical}"
            )
        hashed = re.fullmatch(
            r"(.+?)(?:[ \t]+--hash(?:=|[ \t]+)(?:sha256:[a-fA-F0-9]{64}"
            r"|sha384:[a-fA-F0-9]{96}|sha512:[a-fA-F0-9]{128}))+",
            line,
        )
        if hashed:
            line = hashed.group(1)
        try:
            requirement = Requirement(line)
        except InvalidRequirement as exc:
            raise GeneratedRuntimeError(
                f"generated_runtime_requirements_entry_unsupported: {canonical}"
            ) from exc
        if requirement.url:
            raise GeneratedRuntimeError(
                f"generated_runtime_requirements_url_unsupported: {canonical}"
            )
        return []

    names = tuple(dict.fromkeys(requested))
    _walk_requirements_graph(
        [Path(name) for name in names],
        resolve_file=_resolve,
        on_line=_handle_line,
        line_reader=_uv_requirements_logical_lines,
        allow_cycles=False,
    )
    return names


def local_editable_install_operands(install: str) -> tuple[tuple[str, list[str]], ...]:
    """Read only complete local editable pip declarations; never execute install text."""
    try:
        tokens = shlex.split(install)
    except ValueError:
        return ()
    if tokens[:2] != ["pip", "install"] or not tokens[2:] or len(tokens[2:]) % 2:
        return ()
    operands = []
    for flag, token in zip(tokens[2::2], tokens[3::2]):
        if flag not in {"-e", "--editable"} or not re.fullmatch(
            r"[A-Za-z0-9_./-]+(?:\[[A-Za-z0-9_.-]+(?:,[A-Za-z0-9_.-]+)*\])?", token
        ):
            return ()
        relative, _, groups = token.partition("[")
        if Path(relative).is_absolute() or ".." in Path(relative).parts:
            return ()
        operands.append((relative, groups.rstrip("]").split(",") if groups else []))
    return tuple(operands)


def local_install_extra_claims(
    root: Path,
    install: str,
    *,
    reject_unselectable: bool = False,
    context_excludes: tuple[str, ...] = (),
) -> tuple[tuple[Path, str], ...]:
    operands = []
    for relative, groups in local_editable_install_operands(install):
        owner = (root / relative).resolve()
        manifest = owner / "pyproject.toml"
        if (
            not owner.is_relative_to(root.resolve())
            or not manifest.resolve().is_relative_to(root.resolve())
            or not manifest.is_file()
        ):
            return ()
        operands.append((owner, groups))
    claims = []
    for owner, groups in operands:
        declared = (
            _pyproject_document(owner / "pyproject.toml")
            .get("project", {})
            .get("optional-dependencies", {})
        )
        for group in groups:
            if canonicalize_name(group) not in {
                canonicalize_name(name) for name in declared
            }:
                continue
            try:
                selection = select_python_extras(
                    root,
                    [group],
                    required_owner=owner,
                    context_excludes=context_excludes,
                )
            except GeneratedRuntimeError as exc:
                if reject_unselectable and str(exc).startswith(
                    (
                        "generated_runtime_extra_unknown",
                        "generated_runtime_extra_ambiguous",
                        "generated_runtime_extra_owner_mismatch",
                    )
                ):
                    raise
                continue
            claims.append((owner, selection.names[0]))
    return tuple(claims)


def filter_declared_python_extras(
    root: Path,
    requested: list[str] | tuple[str, ...],
    *,
    context_excludes: tuple[str, ...] = (),
) -> list[str]:
    """Return only extras that are both requested and declared in ``pyproject.toml``."""
    if not requested:
        return []
    declared: set[str] = set()
    root_doc = _pyproject_document(root / "pyproject.toml")
    optional = root_doc.get("project", {}).get("optional-dependencies", {})
    if isinstance(optional, dict):
        declared.update(canonicalize_name(str(name)) for name in optional)
    for member in sorted(python_workspace_members(root)):
        if _context_path_excluded(
            member.relative_to(root) / "pyproject.toml", context_excludes
        ):
            continue
        member_doc = _pyproject_document(member / "pyproject.toml")
        member_opt = member_doc.get("project", {}).get("optional-dependencies", {})
        if isinstance(member_opt, dict):
            declared.update(canonicalize_name(str(name)) for name in member_opt)

    allowed: list[str] = []
    seen: set[str] = set()
    for name in requested:
        if not isinstance(name, str) or not re.fullmatch(
            r"[A-Za-z0-9]+(?:[-_.][A-Za-z0-9]+)*", name
        ):
            continue
        canonical = canonicalize_name(name)
        if canonical in declared and canonical not in seen:
            seen.add(canonical)
            allowed.append(name)
    return allowed


def validate_local_install_extras(
    root: Path,
    install: str,
    extras: list[str],
    *,
    original_claims: tuple[tuple[Path, str], ...] = (),
    context_excludes: tuple[str, ...] = (),
    input_policy: Any | None = None,
) -> None:
    from .input_requests import active_input_policy

    input_policy = active_input_policy(input_policy)
    if input_policy is not None:
        override_extras = input_policy.python_extras_override()
        if override_extras:
            extras = list(
                dict.fromkeys(
                    [
                        *extras,
                        *filter_declared_python_extras(
                            root, override_extras, context_excludes=context_excludes
                        ),
                    ]
                )
            )
    selected = {canonicalize_name(name) for name in extras}
    for owner, name in (
        *original_claims,
        *local_install_extra_claims(
            root, install, reject_unselectable=True, context_excludes=context_excludes
        ),
    ):
        select_python_extras(
            root, [name], required_owner=owner, context_excludes=context_excludes
        )
        if name not in selected:
            pyproject_path = owner / "pyproject.toml"
            rel_pyproject = (
                owner.relative_to(root.resolve()) / "pyproject.toml"
            ).as_posix()
            extra_line = (
                find_pyproject_optional_dependency_line(pyproject_path, name)
                or find_pyproject_line(pyproject_path, "optional-dependencies")
                or 1
            )
            raise GeneratedRuntimeError(
                f"generated_runtime_extra_omitted: {owner.relative_to(root.resolve()) / 'pyproject.toml'} requires {name} in runtime.extras",
                reason=FailureReason(
                    code=ReasonCode.GENERATED_RUNTIME_EXTRA_OMITTED,
                    owner=RepairOwner.SOURCE,
                    candidates=portable_candidates((name,)),
                    evidence=(
                        DiagnosticLocation(source_path=rel_pyproject, line=extra_line),
                    ),
                ),
            )


def _python_extras(
    root: Path,
    runtime: Any | None,
    command: list[str],
    *,
    input_policy: Any | None = None,
) -> PythonExtraSelection:
    from .input_requests import active_input_policy

    input_policy = active_input_policy(input_policy)
    exclusions = _context_excludes(root, runtime, "pyproject.toml", command)
    requested = [str(item) for item in (getattr(runtime, "extras", None) or [])]
    if input_policy is not None:
        override_extras = input_policy.python_extras_override()
        if override_extras:
            allowed = filter_declared_python_extras(
                root, override_extras, context_excludes=exclusions
            )
            requested = list(dict.fromkeys([*requested, *allowed]))
    if requested:
        return select_python_extras(root, requested, context_excludes=exclusions)
    document = _pyproject_document(root / "pyproject.toml")
    declared = document.get("project", {}).get("optional-dependencies", {})
    available = (
        sorted(str(name) for name in declared) if isinstance(declared, dict) else []
    )
    tokens = re.split(r"[^a-z0-9]+", " ".join(command).lower())
    return select_python_extras(
        root,
        [
            extra
            for extra in available
            if extra.lower() not in {"all", "dev", "test", "tests"}
            and extra.lower() in tokens
        ],
        context_excludes=exclusions,
    )


def _python_command(
    root: Path, *, input_policy: Any | None = None
) -> list[str]:
    from .input_requests import active_input_policy

    input_policy = active_input_policy(input_policy)
    chosen = input_policy.entrypoint_choice() if input_policy is not None else None
    scripts = _pyproject_scripts(root / "pyproject.toml")
    if len(scripts) == 1:
        return [scripts[0]]
    if len(scripts) > 1:
        if chosen and chosen in scripts:
            return [chosen]
        raise GeneratedRuntimeError(
            "generated_runtime_entrypoint_ambiguous: multiple pyproject scripts exist: "
            + ", ".join(scripts),
            reason=FailureReason(
                code=ReasonCode.GENERATED_RUNTIME_ENTRYPOINT_AMBIGUOUS,
                owner=RepairOwner.SOURCE,
                candidates=portable_candidates(scripts),
            ),
        )
    candidates = [name for name in _PYTHON_ENTRYPOINTS if root.joinpath(name).is_file()]
    runnable = [
        name
        for name in candidates
        if "__main__"
        in root.joinpath(name).read_text(encoding="utf-8", errors="replace")
        or "cli.run_app"
        in root.joinpath(name).read_text(encoding="utf-8", errors="replace")
    ]
    choices = runnable or candidates
    if len(choices) != 1:
        if chosen and chosen in choices:
            selected = chosen
        else:
            detail = ", ".join(choices) if choices else "none"
            raise GeneratedRuntimeError(
                "generated_runtime_entrypoint_ambiguous: expected exactly one runnable Python "
                f"entrypoint, found {detail}; set runtime.command",
                reason=FailureReason(
                    code=ReasonCode.GENERATED_RUNTIME_ENTRYPOINT_AMBIGUOUS,
                    owner=RepairOwner.SOURCE,
                    candidates=portable_candidates(choices),
                ),
            )
    else:
        selected = choices[0]
    command = ["python", selected]
    content = root.joinpath(selected).read_text(encoding="utf-8", errors="replace")
    if "cli.run_app" in content:
        command.append("start")
    return command


def _pyproject_scripts(path: Path) -> list[str]:
    if not path.is_file():
        return []
    if sys.version_info >= (3, 11):
        try:
            import tomllib

            document = tomllib.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
    else:
        document = _toml_document_py310(path)
        if not isinstance(document, dict):
            return []
    scripts = document.get("project", {}).get("scripts", {})
    return sorted(str(name) for name in scripts) if isinstance(scripts, dict) else []


def _node_install(
    root: Path, *, node_lockfile: str | None = None
) -> tuple[str, str, list[str], str]:
    if node_lockfile is None:
        from .input_requests import active_input_policy

        policy = active_input_policy()
        if policy is not None:
            node_lockfile = policy.node_lockfile_override()
    if root.joinpath("pnpm-lock.yaml").is_file():
        return (
            "pnpm-lock.yaml",
            "pnpm-frozen",
            ["RUN corepack enable && pnpm install --frozen-lockfile"],
            "pnpm",
        )
    if root.joinpath("package-lock.json").is_file():
        if node_lockfile == "ignore_and_resolve":
            from .bundle_author_v2 import _NPM_INSTALL_UNLOCKED

            return (
                "package.json",
                "npm-install-unlocked",
                ["RUN " + shlex.join(_NPM_INSTALL_UNLOCKED)],
                "npm",
            )
        return "package-lock.json", "npm-ci", ["RUN npm ci"], "npm"
    if root.joinpath("yarn.lock").is_file():
        return (
            "yarn.lock",
            "yarn-frozen",
            ["RUN corepack enable && yarn install --immutable"],
            "yarn",
        )
    return "package.json", "npm-install-unlocked", ["RUN npm install"], "npm"


def _node_command(
    root: Path, runner: str, *, input_policy: Any | None = None
) -> list[str]:
    from .input_requests import active_input_policy

    input_policy = active_input_policy(input_policy)
    try:
        package = json.loads(root.joinpath("package.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise GeneratedRuntimeError("generated_runtime_package_json_invalid") from exc
    scripts = package.get("scripts", {})
    if isinstance(scripts, dict) and scripts.get("start"):
        return [runner, "run", "start"] if runner == "npm" else [runner, "start"]
    main = package.get("main")
    if isinstance(main, str) and main and root.joinpath(main).is_file():
        return ["node", main]
    candidates = [name for name in _NODE_ENTRYPOINTS if root.joinpath(name).is_file()]
    if len(candidates) != 1:
        chosen = input_policy.entrypoint_choice() if input_policy is not None else None
        if chosen and chosen in candidates:
            return ["node", chosen]
        detail = ", ".join(candidates) if candidates else "none"
        raise GeneratedRuntimeError(
            "generated_runtime_entrypoint_ambiguous: package.json needs a start script or "
            f"one existing main file, found {detail}; set runtime.command",
            reason=FailureReason(
                code=ReasonCode.GENERATED_RUNTIME_ENTRYPOINT_AMBIGUOUS,
                owner=RepairOwner.SOURCE,
                candidates=portable_candidates(candidates),
            ),
        )
    return ["node", candidates[0]]


def _node_build_steps(root: Path, runner: str, command: list[str]) -> list[str]:
    """Build a submitted Node application when its selected start script needs that phase."""
    try:
        package = json.loads(root.joinpath("package.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    scripts = package.get("scripts", {})
    if not isinstance(scripts, dict) or not scripts.get("build"):
        return []
    selected_start = command in (["npm", "run", "start"], [runner, "start"])
    if not selected_start:
        return []
    invocation = [runner, "run", "build"] if runner == "npm" else [runner, "build"]
    return ["RUN " + shlex.join(invocation)]


def _python_dockerfile(
    version: str,
    dependency: str,
    strategy: str,
    install: list[str],
    command: list[str],
) -> str:
    del dependency, strategy
    return "\n".join(
        [
            f"FROM python:{version}-slim",
            "ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1",
            # Poorly packaged repositories commonly declare Python extensions that
            # only publish wheels for a subset of Python/CPU combinations.  A slim
            # image has no compiler, so otherwise a valid manifest fails depending
            # on the runner architecture (for example webrtcvad on arm64).  This is
            # runtime infrastructure, not a rewrite of the submitted application.
            "RUN apt-get update && apt-get install -y --no-install-recommends build-essential && rm -rf /var/lib/apt/lists/*",
            "WORKDIR /app",
            "COPY . /app",
            *install,
            "RUN groupadd --gid 10001 alk && useradd --uid 10001 --gid 10001 --no-create-home alk && chown -R alk:alk /app",
            "USER 10001:10001",
            "CMD " + json.dumps(command),
            "",
        ]
    )


def _node_dockerfile(
    version: str, dependency: str, install: list[str], command: list[str]
) -> str:
    del dependency
    return "\n".join(
        [
            f"FROM node:{version}-slim",
            "WORKDIR /app",
            "COPY --chown=node:node . /app",
            *install,
            "USER node",
            "CMD " + json.dumps(command),
            "",
        ]
    )


def _command_file_candidates(component: Path, token: str) -> list[Path]:
    """Resolve relative files, container /app paths, and Python module specs."""
    cleaned = token.strip()
    if not cleaned:
        return []
    candidates: list[Path] = []
    if cleaned.startswith("/app/"):
        rel = cleaned.removeprefix("/app/").lstrip("/")
        if rel:
            candidates.append(Path(rel))
    else:
        path = Path(cleaned)
        if not path.is_absolute() and ".." not in path.parts:
            candidates.append(path)
    module_part = cleaned.split(":", 1)[0]
    if (
        module_part
        and not module_part.startswith("-")
        and "/" not in module_part
        and "\\" not in module_part
        and all(part.isidentifier() for part in module_part.split("."))
    ):
        rel_mod = Path(*module_part.split("."))
        candidates.extend(
            [
                rel_mod.with_suffix(".py"),
                rel_mod / "__init__.py",
                Path("src") / rel_mod.with_suffix(".py"),
                Path("src") / rel_mod / "__init__.py",
            ]
        )
    resolved: list[Path] = []
    for candidate in candidates:
        if (
            candidate.is_absolute()
            or ".." in candidate.parts
            or any(part in _IGNORED_DIRECTORIES for part in candidate.parts)
        ):
            continue
        try:
            if component.joinpath(candidate).is_file():
                resolved.append(candidate)
        except OSError:
            continue
    return resolved


def _required_context_paths(
    component: Path, dependency: str, command: Sequence[str]
) -> set[Path]:
    required = {
        Path(name)
        for name in (dependency, "pyproject.toml", "package.json")
        if name and component.joinpath(name).is_file()
    }
    tokens = list(command)
    if (
        len(tokens) >= 3
        and Path(tokens[0]).name in {"sh", "bash"}
        and tokens[1] in {"-c", "-lc"}
    ):
        try:
            tokens.extend(shlex.split(tokens[2]))
        except ValueError:
            pass
    for token in tokens:
        required.update(_command_file_candidates(component, token))
    return required


def _context_excludes(
    component: Path, runtime: Any | None, dependency: str, command: list[str]
) -> tuple[str, ...]:
    required = _required_context_paths(component, dependency, command)
    values: set[str] = set()
    for raw in getattr(runtime, "context_excludes", None) or []:
        if any(char in str(raw) for char in "?[]"):
            raise GeneratedRuntimeError(
                f"generated_runtime_context_exclude_pattern_unsupported: {raw}"
            )
        relative = Path(str(raw))
        if relative.is_absolute() or not relative.parts or ".." in relative.parts:
            raise GeneratedRuntimeError(
                f"generated_runtime_context_exclude_invalid: {raw}"
            )
        normalized = relative.as_posix().removeprefix("./")
        matched = list(component.glob(normalized)) if "*" in normalized else [component / normalized]
        matched = [target for target in matched if target.exists() or target.is_symlink()]
        if not matched:
            # Generated/local state files are commonly listed even before the
            # first run creates them. A missing exclusion is already excluded
            # from the immutable build context and is therefore safe to ignore.
            continue
        try:
            for target in matched:
                target.resolve().relative_to(component.resolve())
        except ValueError as exc:
            raise GeneratedRuntimeError(
                f"generated_runtime_context_exclude_invalid: {raw}"
            ) from exc
        if any(_context_path_excluded(path, (normalized,)) for path in required):
            raise GeneratedRuntimeError(
                f"generated_runtime_context_exclude_required: {normalized}"
            )
        values.add(normalized)
    return tuple(sorted(values))


def _context_path_excluded(relative: Path, exclusions: tuple[str, ...]) -> bool:
    def matches(path: Path, value: str) -> bool:
        if path.match(value):
            return True
        if value.startswith("**/"):
            rest = value.removeprefix("**/")
            return any(
                matches(Path(*path.parts[idx:]), rest)
                for idx in range(len(path.parts))
            )
        if "/**/" in value:
            head, _, tail = value.partition("/**/")
            head_path = Path(head)
            if head and path.is_relative_to(head_path):
                sub = path.relative_to(head_path)
                return any(
                    matches(Path(*sub.parts[idx:]), tail)
                    for idx in range(len(sub.parts))
                )
        return False

    return any(
        relative == Path(value)
        or Path(value) in relative.parents
        or ("*" in value and matches(relative, value))
        for value in exclusions
    )


def _copy_sanitized_context(
    source: Path,
    destination: Path,
    exclusions: tuple[str, ...] = (),
    required: Collection[Path] = (),
) -> None:
    count = 0
    total = 0
    rejected_files: list[str] = []
    source = source.resolve()

    def copy_file(path: Path, relative: Path) -> None:
        nonlocal count, total
        if _sensitive_file(relative, path):
            return
        try:
            info = path.stat()
        except OSError as exc:
            raise GeneratedRuntimeError(
                f"generated_runtime_file_unreadable: {relative.as_posix()}"
            ) from exc
        if not stat.S_ISREG(info.st_mode):
            raise GeneratedRuntimeError(
                f"generated_runtime_file_type_unsupported: {relative.as_posix()}"
            )
        if info.st_size > _MAX_FILE_BYTES:
            raise GeneratedRuntimeError(
                f"generated_runtime_file_too_large: {relative.as_posix()}"
            )
        count += 1
        total += info.st_size
        if count > _MAX_FILES or total > _MAX_CONTEXT_BYTES:
            raise GeneratedRuntimeError("generated_runtime_context_limit_exceeded")
        try:
            inspect_public_file(path)
        except ValueError:
            rejected_files.append(relative.as_posix())
            return
        except OSError as exc:
            raise GeneratedRuntimeError(
                f"generated_runtime_file_unreadable: {relative.as_posix()}"
            ) from exc
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            shutil.copy2(path, target, follow_symlinks=True)
        except PermissionError as exc:
            raise GeneratedRuntimeError(
                f"generated_runtime_file_unreadable: {relative.as_posix()}"
            ) from exc

    def copy_directory(
        directory: Path, relative_directory: Path, ancestors: frozenset[Path]
    ) -> None:
        resolved_directory = directory.resolve()
        try:
            resolved_directory.relative_to(source)
        except ValueError as exc:
            raise GeneratedRuntimeError(
                f"generated_runtime_symlink_forbidden: {relative_directory.as_posix()}"
            ) from exc
        if resolved_directory in ancestors:
            raise GeneratedRuntimeError(
                f"generated_runtime_symlink_cycle: {relative_directory.as_posix()}"
            )
        next_ancestors = ancestors | {resolved_directory}
        try:
            entries = sorted(directory.iterdir(), key=lambda item: item.name)
        except OSError as exc:
            raise GeneratedRuntimeError(
                f"generated_runtime_file_unreadable: {relative_directory.as_posix() or '.'}"
            ) from exc
        for path in entries:
            relative = relative_directory / path.name
            if _context_path_excluded(relative, exclusions):
                continue
            if (
                path.name in _IGNORED_DIRECTORIES
                and not path.is_symlink()
                and path.is_dir()
            ):
                continue
            if path.is_symlink():
                try:
                    resolved = path.resolve(strict=True)
                    resolved.relative_to(source)
                except (OSError, RuntimeError, ValueError) as exc:
                    raise GeneratedRuntimeError(
                        f"generated_runtime_symlink_forbidden: {relative.as_posix()}"
                    ) from exc
                if resolved.is_dir():
                    copy_directory(resolved, relative, next_ancestors)
                else:
                    copy_file(resolved, relative)
            elif path.is_dir():
                copy_directory(path, relative, next_ancestors)
            elif path.is_file():
                copy_file(path, relative)
            else:
                raise GeneratedRuntimeError(
                    f"generated_runtime_file_type_unsupported: {relative.as_posix()}"
                )

    copy_directory(source, Path(), frozenset())
    if rejected_files:
        required_files = [
            relative for relative in rejected_files if Path(relative) in required
        ]
        raise GeneratedRuntimeError(
            "generated_runtime_secret_material_detected: "
            + json.dumps(
                {
                    "files": rejected_files[:32],
                    "total": len(rejected_files),
                    "required": required_files[:32],
                }
            )
        )


def _sensitive_file(relative: Path, source: Path) -> bool:
    name = relative.name.lower()
    return (
        (name in _SECRET_NAMES and not is_public_npm_config(source))
        or name.startswith(".env.")
        or (
            relative.suffix.lower() in _SECRET_SUFFIXES
            and not (relative.suffix.lower() == ".pem" and is_public_pem(source))
        )
    )


__all__ = [
    "GENERATED_DOCKERFILE",
    "GENERATED_PLAN",
    "GeneratedRuntimeError",
    "GeneratedRuntimePlan",
    "can_generate_runtime",
    "detect_generated_runtime",
    "prepare_generated_runtime",
]
