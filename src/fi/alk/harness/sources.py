"""Where an agent comes from, and how a session reaches it.

A folder of source code is one kind of agent, not the only kind. The same agent may arrive as a
provider connection with a system prompt and a tool schema, as a platform definition, or as a
spec somebody pasted in. The stage that reads an agent is the same in all of those cases; what
differs is where it looks and what it is allowed to touch.

So the method stays in the skill and the location lives here. Supporting a new kind of agent is
registering one class, not editing any stage.
"""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Protocol
from urllib.parse import urlsplit


class AgentSource(Protocol):
    """Everything a stage needs in order to reach one agent."""

    kind: str
    name: str

    def workdir(self) -> Path:
        """The directory the session runs in."""

    def builtin_tools(self) -> tuple[str, ...]:
        """Built-in tools this source needs granted."""

    def servers(self) -> dict[str, Any]:
        """In-process tool servers this source provides, if any."""

    def briefing(self) -> str:
        """What to tell the model about where this agent's truth lives."""


_IGNORED_DIRS = frozenset(
    {
        ".git",
        ".venv",
        "node_modules",
        "__pycache__",
        ".next",
        ".nuxt",
        ".svelte-kit",
        ".turbo",
        ".mastra",
        ".cache",
        ".parcel-cache",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".tox",
        ".eggs",
        ".vercel",
        ".nyc_output",
    }
)
_LOCKFILES = frozenset(
    {
        "package-lock.json",
        "pnpm-lock.yaml",
        "yarn.lock",
        "bun.lock",
        "bun.lockb",
        "uv.lock",
        "poetry.lock",
        "Pipfile.lock",
        "Cargo.lock",
        "composer.lock",
        "Gemfile.lock",
    }
)
_BINARY_SUFFIXES = frozenset(
    {
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".ico",
        ".svg",
        ".bmp",
        ".woff",
        ".woff2",
        ".ttf",
        ".eot",
        ".otf",
        ".mp3",
        ".mp4",
        ".wav",
        ".ogg",
        ".webm",
        ".mov",
        ".pdf",
        ".zip",
        ".tar",
        ".gz",
        ".bz2",
        ".xz",
        ".7z",
        ".jar",
        ".whl",
        ".pyc",
        ".pyo",
        ".so",
        ".dylib",
        ".dll",
        ".exe",
        ".wasm",
    }
)
_SMALL_REPO_FILE_LIMIT = 30
_MAX_INDEXED_FILES = 240
_MAX_LOCKFILES = 20


@dataclass
class RepoSource:
    """An agent that exists as source code on disk."""

    name: str
    root: Path
    kind: str = "repo"
    # The folder of the repository this agent lives in; the root stays the working directory
    # so a project file above the folder remains reachable.
    subfolder: str = ""

    def workdir(self) -> Path:
        return self.root

    def builtin_tools(self) -> tuple[str, ...]:
        return ("Read", "Glob", "Grep")

    def servers(self) -> dict[str, Any]:
        return {}

    def _indexed_files(self) -> tuple[list[str], list[str], bool, bool]:
        from .backends.files import secret_text
        from .source_folder import SubfolderNotFound, agent_folder

        base = listed = self.root
        missing = False
        if self.subfolder:
            base = self.root.resolve()
            try:
                listed = agent_folder(self.root, self.subfolder)
            except SubfolderNotFound:
                missing = True
        indexed: list[str] = []
        lockfiles: list[str] = []
        truncated = False
        if not missing and listed.is_dir():
            for current, dirnames, filenames in os.walk(listed):
                # Prune ignored directories before descending so large node_modules/.git trees
                # are never traversed.
                dirnames[:] = sorted(d for d in dirnames if d not in _IGNORED_DIRS)
                current_path = Path(current)
                for filename in sorted(filenames):
                    path = current_path / filename
                    try:
                        relative = path.relative_to(base)
                    except ValueError:
                        continue
                    if any(part in _IGNORED_DIRS for part in relative.parts) or not path.is_file():
                        continue
                    posix = relative.as_posix()
                    if secret_text(posix):
                        # A listed file is not named to the model, in the list or anywhere else.
                        continue
                    if filename in _LOCKFILES:
                        if len(lockfiles) < _MAX_LOCKFILES:
                            lockfiles.append(posix)
                        continue
                    if path.suffix.lower() in _BINARY_SUFFIXES:
                        continue
                    if len(indexed) >= _MAX_INDEXED_FILES:
                        truncated = True
                        break
                    indexed.append(posix)
                if truncated:
                    break
        return indexed, lockfiles, missing, truncated

    def _file_list_briefing(
        self, indexed: list[str], lockfiles: list[str], *, truncated: bool = False
    ) -> str:
        count_label = f"first {len(indexed)} files" if truncated else f"{len(indexed)} files"
        size_hint = (
            " (small repository: batch related files with parallel Read calls and finish directly "
            "without spawning agent_reader sub-agents)"
            if not truncated and 0 < len(indexed) <= _SMALL_REPO_FILE_LIMIT
            else ""
        )
        lines = [
            f"Start from this pre-indexed source/config file list ({count_label}){size_hint} "
            "and read only relevant files:",
            *(f"- {name}" for name in indexed),
        ]
        if lockfiles:
            lines.append(
                "Lockfiles present (do not Read — only note the package manager): "
                + ", ".join(lockfiles)
            )
        return "\n".join(lines)

    def briefing(self) -> str:
        indexed, lockfiles, missing, truncated = self._indexed_files()
        return (
            f"This agent is a repository at {self.root}. Its truth is the source code: the tool "
            "registrations, the function signatures, the validation logic, and whatever holds "
            "its data. Read it with Read, Glob and Grep. Documentation describes intent; the "
            "code describes behaviour, and where they disagree the code wins. Never glob the "
            "entire repository: dependency caches such as .venv and node_modules are irrelevant. "
            f"{self._folder_note(missing)}"
            f"{self._file_list_briefing(indexed, lockfiles, truncated=truncated)}"
        )

    def _folder_note(self, missing: bool) -> str:
        if not self.subfolder:
            return ""
        if missing:
            return (
                f"The folder {self.subfolder!r} was named as this agent, but it is not in this "
                "repository at the commit being built, is not a folder, or is empty. There is "
                "no agent to read, and no description can be saved. "
            )
        return (
            f"The agent is the folder {self.subfolder} of this repository. Other folders hold "
            "other work and are not this agent. Files above it, such as a project file, may "
            f"apply to it. runtime.workdir is {self.subfolder} or a folder inside it, written "
            "from the repository root, as are evidence paths and system_prompt_from. "
            "runtime.command and workspaces are relative to runtime.workdir: the agent starts "
            "there. "
        )


@dataclass
class GitHubSource(RepoSource):
    """A public GitHub repository cloned into this harness session."""

    url: str = ""
    kind: str = "github"

    def briefing(self) -> str:
        indexed, lockfiles, missing, truncated = self._indexed_files()
        return (
            f"This agent was cloned from {self.url or 'GitHub'} into {self.root}. Its truth is "
            "the cloned source code: the tool registrations, function signatures, validation "
            "logic, and whatever holds its data. Read it with Read, Glob and Grep. "
            f"{self._folder_note(missing)}"
            f"{self._file_list_briefing(indexed, lockfiles, truncated=truncated)}"
        )


def clone_github_repository(url: str, destination: Path) -> Path:
    """Shallow-clone one public GitHub repository into a session-owned directory."""
    from .github import parse_github_location

    try:
        location = parse_github_location(url)
    except ValueError as exc:
        raise ValueError(
            "use a public HTTPS GitHub repository or branch URL, such as "
            "https://github.com/owner/repo/tree/branch"
        ) from exc
    if destination.exists():
        raise ValueError(f"the session source directory already exists: {destination}")

    destination.parent.mkdir(parents=True, exist_ok=True)
    command = ["git", "clone", "--depth", "1"]
    if location.ref:
        command.extend(["--branch", location.ref])
    command.extend([location.clone_url, str(destination)])
    completed = subprocess.run(
        command,
        capture_output=True,
        check=False,
        text=True,
    )
    if completed.returncode:
        detail = completed.stderr.strip() or "git clone failed"
        raise RuntimeError(detail)
    return destination


@dataclass
class SpecSource:
    """An agent supplied directly as a prompt and a tool schema, with no repository.

    This is the shape a hosted provider gives back, so it is also the fallback whenever a
    connection can be read once and handed over as text.
    """

    name: str
    system_prompt: str
    tool_schema: list[dict[str, Any]] = field(default_factory=list)
    data: dict[str, Any] = field(default_factory=dict)
    scratch: Path = Path(".")
    kind: str = "spec"

    def workdir(self) -> Path:
        return self.scratch

    def builtin_tools(self) -> tuple[str, ...]:
        return ()

    def servers(self) -> dict[str, Any]:
        return {}

    def briefing(self) -> str:
        parts = [
            "This agent is supplied as a definition, not a repository. Everything knowable "
            "about it is below; there is no code to open, so do not guess at anything absent.",
            f"SYSTEM PROMPT:\n{self.system_prompt}",
        ]
        if self.tool_schema:
            parts.append(
                f"TOOL SCHEMA:\n{json.dumps(self.tool_schema, indent=2)[:6000]}"
            )
        if self.data:
            parts.append(f"DATA:\n{json.dumps(self.data, indent=2)[:6000]}")
        return "\n\n".join(parts)


@dataclass
class ProviderSource:
    """A sanitized definition of an external target, fetched or supplied by the user.

    A connect-only provider agent has no repository in the sandbox.  Representing its empty
    source directory as a :class:`RepoSource` gives an authoring model filesystem tools and can
    make it wander outside that directory looking for an implementation.  The provider profile
    is the complete source of truth for this mode, so expose only that profile and no file tools.
    """

    name: str
    profile: dict[str, Any]
    scratch: Path = Path(".")
    kind: str = "provider"

    def workdir(self) -> Path:
        return self.scratch

    def builtin_tools(self) -> tuple[str, ...]:
        return ()

    def servers(self) -> dict[str, Any]:
        return {}

    def briefing(self) -> str:
        from .provider_import import without_prompt_check

        shown = without_prompt_check(self.profile)
        return (
            "This is an external agent, not a repository. The sanitized definition below is "
            "the only supplied source of truth. A phone or LiveKit connection may contain just the "
            "user-supplied prompt; it is not a verified provider inspection. There is no source "
            "code to search or open. Do not invent behavior or tool inputs absent from this "
            "definition.\n\n"
            "Its `tools` list names every tool the agent can call, the provider's own controls "
            "included: a call transfer or an end-call tool is one of the agent's tools even with "
            "no function or arguments. Record each one in the contract's tools under the same "
            "name, with its destinations and what it does to the call in its effects.\n\n"
            f"PROVIDER DEFINITION:\n{json.dumps(shown, indent=2, sort_keys=True)}"
        )


def _endpoint_origin(endpoint: str) -> str:
    """Return ``scheme://host[:port]`` with any userinfo, path, query, and fragment stripped."""
    parsed = urlsplit(str(endpoint or "").strip())
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").strip().lower()
    if not scheme or not host:
        return "<unconfigured>"
    try:
        port = parsed.port
    except ValueError:
        port = None
    default_port = (scheme == "https" and port == 443) or (
        scheme == "http" and port == 80
    )
    if port is not None and not default_port:
        return f"{scheme}://{host}:{port}"
    return f"{scheme}://{host}"


@dataclass
class RemoteCuaSource:
    """A remote ``alk.cua-turn.v1`` endpoint driving a browser or desktop surface.

    There is no repository and no system prompt in the sandbox. Exposing only the endpoint
    origin and surface metadata prevents the authoring model from reading an empty directory or
    inventing tools that belong to the harness surface executor.
    """

    name: str
    endpoint_origin: str
    surface: Literal["browser", "desktop"]
    viewport: tuple[int, int] = (1280, 800)
    sites: tuple[str, ...] = ()
    local_world: bool = True
    scratch: Path = Path(".")
    kind: str = "cua_endpoint"

    @classmethod
    def from_job(
        cls,
        job: Any,
        *,
        name: str,
        scratch: Path = Path("."),
    ) -> "RemoteCuaSource":
        from .browser_environment import (
            remote_cua_surface,
            simulated_site_hosts,
            surface_config,
        )

        surface = remote_cua_surface(job)
        if surface is None:
            raise ValueError("job is not a remote cua_endpoint target")
        metadata = getattr(job, "metadata", None)
        cfg = surface_config(metadata)
        sim_hosts = simulated_site_hosts(metadata)
        sites = tuple(dict.fromkeys((*sim_hosts, *cfg.allowed_sites)))
        endpoint = str(getattr(getattr(job, "source", None), "endpoint", "") or "")
        return cls(
            name=name,
            endpoint_origin=_endpoint_origin(endpoint),
            surface=surface,
            viewport=(cfg.viewport_width, cfg.viewport_height),
            sites=sites,
            local_world=bool(cfg.local_world),
            scratch=Path(scratch),
        )

    def workdir(self) -> Path:
        return self.scratch

    def builtin_tools(self) -> tuple[str, ...]:
        return ()

    def servers(self) -> dict[str, Any]:
        return {}

    def briefing(self) -> str:
        width, height = self.viewport
        local_world_state = "on" if self.local_world else "off"
        sites_text = ", ".join(self.sites) if self.sites else "none configured on the job"
        if self.surface == "browser":
            surface_guidance = (
                "For this browser surface, declare at least one `mode: \"simulated\"` site "
                "under `.test` in `surface.sites` for the web application this agent operates "
                "(any sites configured on the job are merged in automatically)."
            )
        else:
            surface_guidance = (
                "For this desktop surface, list `desktop_apps` in `surface` if the job "
                "implies specific desktop applications."
            )
        return (
            f"This agent is a remote `alk.cua-turn.v1` CUA endpoint at `{self.endpoint_origin}`. "
            "There is no source code repository and no system prompt to inspect.\n\n"
            f"- Surface: `{self.surface}`\n"
            f"- Viewport: `{width}x{height}`\n"
            f"- Local sandbox world: `{local_world_state}`\n"
            f"- Job site hosts: {sites_text}\n\n"
            "Each turn the harness sends the endpoint a screenshot, current URL, accessibility "
            "tree, and the harness's built-in surface tools, and the endpoint returns actions.\n\n"
            "Contract rules for this remote CUA endpoint:\n"
            "- Keep `tools` empty (`[]`): the endpoint's actions are the harness's surface tools, "
            "not customer-defined backend tools.\n"
            "- Omit `runtime`, `interface`, `system_prompt_from`, and `data_store`.\n"
            f"- {surface_guidance}\n"
            f"- `modality` (`\"chat\"`) and `environment_needs` (`[\"{self.surface}\"]`) are "
            "determined by the job, not inferred from reading source code."
        )


_REGISTRY: dict[str, Callable[..., AgentSource]] = {
    "repo": lambda **kw: RepoSource(
        name=kw["name"], root=Path(kw["root"]), subfolder=kw.get("subfolder") or ""
    ),
    "github": lambda **kw: GitHubSource(
        name=kw["name"], root=Path(kw["root"]), url=kw.get("url", "")
    ),
    "spec": lambda **kw: SpecSource(
        name=kw["name"],
        system_prompt=kw.get("system_prompt", ""),
        tool_schema=kw.get("tool_schema") or [],
        data=kw.get("data") or {},
        scratch=Path(kw.get("scratch", ".")),
    ),
    "provider": lambda **kw: ProviderSource(
        name=kw["name"],
        profile=kw.get("profile") or {},
        scratch=Path(kw.get("scratch", ".")),
    ),
    "cua_endpoint": lambda **kw: RemoteCuaSource.from_job(
        kw["job"],
        name=kw["name"],
        scratch=Path(kw.get("scratch", ".")),
    ),
}


def register_source(kind: str, factory: Callable[..., AgentSource]) -> None:
    """Add a kind of agent. A provider connection is a class and one line here."""
    _REGISTRY[kind] = factory


def resolve(kind: str, **kwargs: Any) -> AgentSource:
    if kind not in _REGISTRY:
        raise NotImplementedError(
            f"no agent source of kind {kind!r}; registered kinds are "
            f"{', '.join(sorted(_REGISTRY))}"
        )
    # An empty root used to resolve to the current directory, which is worse than failing: every
    # later stage then reads a real path, finds the harness's own repository, and reports that the
    # agent has no code on disk. Nothing downstream can tell that apart from an agent that really
    # was given as a specification.
    if "root" in kwargs and not str(kwargs.get("root") or "").strip():
        raise ValueError(
            f"a {kind!r} source needs the path its code lives at, and none was given. If this "
            "agent has no code on disk, it is not this kind of source."
        )
    return _REGISTRY[kind](**kwargs)


def supported() -> tuple[str, ...]:
    return tuple(sorted(_REGISTRY))
