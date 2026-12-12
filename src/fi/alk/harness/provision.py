"""Provision the runtime an agent repository already describes.

The source repository is the authority for infrastructure.  If it ships a Compose file, the
harness starts that file under an isolated project name, substitutes free host ports, waits for
its health checks, and records the URLs that the agent must receive.  It does not ask a model to
rewrite Dockerfiles, migrations, seed data, or service implementations.

This module deliberately has no Docker SDK dependency.  Compose itself is the parser and the
lifecycle manager, so every Compose feature the user's project supports keeps working here too.
"""

from __future__ import annotations

import glob
import hashlib
import json
import logging
import os
import posixpath
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any
from urllib import error as urllib_error
from urllib import request as urllib_request
from urllib.parse import quote, urlsplit, urlunsplit

import yaml

from .packaging import PackagingKind, inspect_packaging
from .generated_runtime import (
    GENERATED_DOCKERFILE,
    GeneratedRuntimeError,
    GeneratedRuntimePlan,
    can_generate_runtime,
    prepare_generated_runtime,
)
from .livekit_source import infer_livekit_agent_name_from_source
from .service_catalog import address, profile_for
from .secrets import (
    CONTROLLER_CONNECTION_NAMES,
    RUNTIME_CONFIGURATION_NAMES_ENV,
    agent_value_name_reserved,
    client_name_reserved,
    tool_credential_name,
    controller_name_reserved,
    runner_name_reserved,
    target_provider_aliases,
    runtime_configuration_value,
)
from .source_discovery import parse_schema_from_entries

logger = logging.getLogger(__name__)

MANIFEST = "environment.json"
COMPOSE_FILES = (
    "compose.yaml",
    "compose.yml",
    "docker-compose.yaml",
    "docker-compose.yml",
)

# ${TOOLS_PORT:-18090}:8080 is the common way a repository makes a published port movable.
_PORT_VARIABLE = re.compile(
    r"\$\{(?P<name>[A-Za-z_][A-Za-z0-9_]*)(?::-?(?P<default>\d+))?\}"
    r"\s*:\s*(?P<target>\d+)"
)
# Covers os.environ.get/getenv and the equivalent bracket lookup.  The default URL is useful:
# it identifies which published service this setting points to without guessing from its name.
_URL_SETTING = re.compile(
    r"(?:os\.(?:environ\.get|getenv)\(\s*|os\.environ\[\s*)"
    r"[\"'](?P<name>[A-Za-z_][A-Za-z0-9_]*)[\"']"
    r"(?:\s*,\s*[\"'](?P<url>[a-zA-Z][a-zA-Z0-9+.-]*://[^\"']+)[\"'])?"
)
_JS_URL_SETTING = re.compile(
    r"process\.env\.(?P<name>[A-Z][A-Z0-9_]{2,})\s*(?:\?\?|\|\|)\s*"
    r"[\"'](?P<url>[a-zA-Z][a-zA-Z0-9+.-]*://[^\"']+)[\"']"
)
_DOTENV_URL_SETTING = re.compile(
    r"(?m)^\s*(?P<name>[A-Z][A-Z0-9_]{2,})\s*=\s*"
    r"(?P<url>[a-zA-Z][a-zA-Z0-9+.-]*://\S+)\s*$"
)
_ENV_NAME = re.compile(
    r"(?:os\.(?:environ\.get|getenv)\(\s*|os\.environ\[\s*|process\.env\.)"
    r"[\"']?(?P<name>[A-Z][A-Z0-9_]{2,})"
)


class ProvisionError(RuntimeError):
    """The source environment could not be discovered, started, or inspected."""


@dataclass
class ProvisionedEnvironment:
    source: str
    compose_file: str
    project: str
    compose_override_file: str = ""
    services: list[str] = field(default_factory=list)
    port_variables: dict[str, str] = field(default_factory=dict)
    overrides: dict[str, str] = field(default_factory=dict)
    internal_overrides: dict[str, str] = field(default_factory=dict)
    service_endpoints: list[dict[str, Any]] = field(default_factory=list)
    runtime_services: list[str] = field(default_factory=list)
    runtime_container: str = ""
    runtime_trace_volume: str = ""
    runtime_trace_path: str = ""
    # Container-port -> runner-reachable address for conversational ingress. Values are
    # ephemeral localhost bindings locally or private container-network addresses in a hosted
    # runner. They contain no credentials and disappear when the runtime is stopped.
    runtime_endpoints: dict[str, str] = field(default_factory=dict)
    runner_network: str = ""
    running: bool = False
    source_fingerprint: str = ""
    provision_seconds: float = 0.0
    managed: bool = False
    generated_runtime_plan: str = ""
    runtime_fingerprint: str = ""
    # Names only. Values are resolved from the job secret environment immediately before the
    # ephemeral worker starts and are never serialized into environment.json or a bundle.
    runtime_configuration_names: list[str] = field(default_factory=list)
    # Names only: the job's own settings Compose also reads for itself (a proxy, CA bundle or
    # locale), skipped rather than handed over until they can go to the agent's own service
    # (a later change). Shown to the owner in the job's result.
    skipped_setting_names: list[str] = field(default_factory=list)

    def save(self, destination: Path) -> Path:
        destination.mkdir(parents=True, exist_ok=True)
        target = destination / MANIFEST
        target.write_text(json.dumps(asdict(self), indent=2), encoding="utf-8")
        return target

    @classmethod
    def load(cls, destination: Path) -> ProvisionedEnvironment | None:
        target = Path(destination) / MANIFEST
        if not target.exists():
            return None
        record = json.loads(target.read_text(encoding="utf-8"))
        # Keep the fields this kit knows: a newer kit may have written more (a rolled-back
        # template reading a newer kit's record), and that must not stop the job.
        known = {item.name for item in fields(cls)}
        return cls(**{key: value for key, value in record.items() if key in known})


def compose_file(source: str | Path) -> Path | None:
    root = Path(source).expanduser().resolve()
    for name in COMPOSE_FILES:
        candidate = root / name
        if candidate.is_file():
            return candidate
    packaging = inspect_packaging(root)
    if packaging.ready and packaging.selected_kind is PackagingKind.COMPOSE:
        assert packaging.selected_path is not None
        return root / packaging.selected_path
    return None


_FINGERPRINT_IGNORED = {
    ".git",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".venv",
    "__pycache__",
    "node_modules",
}


def source_fingerprint(source: str | Path, *, exclude: str | Path | None = None) -> str:
    """Identify the sanitized source tree used by platform uploads and bundle provenance."""
    root = Path(source).expanduser().resolve()
    excluded = Path(exclude).expanduser().resolve() if exclude is not None else None
    if excluded == root:
        raise ProvisionError("source_fingerprint_exclusion_is_source")
    from .source_files import source_files

    digest = hashlib.sha256()
    exclusions = {excluded} if excluded is not None and excluded.is_relative_to(root) else set()
    try:
        entries = sorted(source_files(root, exclusions))
    except OSError as exc:
        raise ProvisionError(f"could not fingerprint {root}: {exc}") from exc
    for path, relative_name in entries:
        relative = relative_name.encode()
        digest.update(len(relative).to_bytes(8, "big"))
        digest.update(relative)
        try:
            with path.open("rb") as source_file:
                while chunk := source_file.read(1024 * 1024):
                    digest.update(chunk)
        except OSError as exc:
            raise ProvisionError(f"could not fingerprint {path}: {exc}") from exc
    return digest.hexdigest()


def local_build_fingerprint(source: str | Path, *, exclude: str | Path | None = None) -> str:
    """Hash local build inputs, including configuration and link targets.

    Local Compose consumes files that cannot be uploaded, such as .env. Keep its cache
    identity independent of upload selection. Record links without following them so a
    submitted link cannot make fingerprinting read arbitrary host files.
    """
    root = Path(source).expanduser().resolve()
    excluded = Path(exclude).expanduser().resolve() if exclude is not None else None
    if excluded == root:
        raise ProvisionError("source_fingerprint_exclusion_is_source")
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        if (excluded is not None and excluded.is_relative_to(root)
                and path.is_relative_to(excluded)):
            continue
        if any(part in _FINGERPRINT_IGNORED for part in path.relative_to(root).parts):
            continue
        relative = path.relative_to(root).as_posix().encode()
        if path.is_symlink():
            target = os.readlink(path).encode(errors="surrogateescape")
            digest.update(len(relative).to_bytes(8, "big"))
            digest.update(relative)
            digest.update(b"\0symlink\0")
            digest.update(target)
            continue
        if not path.is_file():
            continue
        try:
            with path.open("rb") as stream:
                if path.name.startswith("._") and stream.read(4) == b"\x00\x05\x16\x07":
                    continue
                stream.seek(0)
                digest.update(len(relative).to_bytes(8, "big"))
                digest.update(relative)
                while chunk := stream.read(1024 * 1024):
                    digest.update(chunk)
        except OSError as exc:
            raise ProvisionError(f"could not fingerprint {path}: {exc}") from exc
    return digest.hexdigest()


def _free_port() -> int:
    with socket.socket() as held:
        held.bind(("127.0.0.1", 0))
        return int(held.getsockname()[1])


def port_variables(path: Path) -> dict[str, str]:
    """Ask Docker to allocate every interpolated host port atomically.

    Binding a temporary socket to discover a free port and releasing it before
    Compose starts is inherently racy: another concurrent world can claim the
    port in that gap. A published port of zero delegates allocation to Docker at
    container creation, and ``_published_port`` resolves the assigned value once
    the service is running.
    """
    text = path.read_text(encoding="utf-8")
    assigned: dict[str, str] = {}
    for match in _PORT_VARIABLE.finditer(text):
        name = match.group("name")
        if name in assigned:
            continue
        assigned[name] = "0"
    return assigned


def _declared_port_targets(path: Path) -> dict[int, int]:
    """Map the repository's default host ports to their container ports."""
    targets: dict[int, int] = {}
    for match in _PORT_VARIABLE.finditer(path.read_text(encoding="utf-8")):
        if match.group("default"):
            targets[int(match.group("default"))] = int(match.group("target"))
    return targets


# Compose interpolates ``${NAME}`` in the job's own file, and runs git, credential helpers and
# buildx as subprocesses of its own. So the job's values reach it through an env file only, never
# its process environment, and that environment is the branch base below and nothing else.
#
# Under the sandbox server (``ALK_RUNTIME_CONFIGURATION_NAMES`` is set in the worker) the base is
# the client settings ``secrets.worker_environment`` passes. On a bare CLI run it is the
# developer's own shell minus the names ALK and the platform own.
_CLIENT_ENVIRONMENT_NAMES = (
    "PATH",
    "HOME",
    "TMPDIR",
    "LANG",
    "LC_ALL",
    "DOCKER_HOST",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
)
_LOCAL_DENIED_EXACT = frozenset({"FI_API_KEY", "FI_SECRET_KEY"})
_LOCAL_DENIED_PREFIXES = ("AGENTCC_", "ALK_", "HARNESS_")
_REMOTE_INCLUDES_OFF = {
    "COMPOSE_EXPERIMENTAL_GIT_REMOTE": "0",
    "COMPOSE_EXPERIMENTAL_OCI_REMOTE": "0",
}
# Both supported Compose versions say this when a remote git include is switched off.
_GIT_REMOTE_DISABLED = "git remote resource is disabled"
# Both supported Compose versions word an env file they cannot parse this way, and put the
# offending line, which can be a host file's content, after it.
_ENV_FILE_PARSE_ERROR = ("unexpected character", "in variable name")
_ENV_FILE_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")


def _local_denied(name: str) -> bool:
    """True for a name a bare-CLI run must not hand to a job's Compose file from the shell."""
    return name in _LOCAL_DENIED_EXACT or name.startswith(_LOCAL_DENIED_PREFIXES)


def _under_sandbox() -> bool:
    # ``in``, never truthiness: the sandbox server sets the manifest to "" for a job with no
    # environment values, and that worker must still take the strict branch.
    return RUNTIME_CONFIGURATION_NAMES_ENV in os.environ


def _compose_base() -> dict[str, str]:
    if _under_sandbox():
        return {
            name: os.environ[name]
            for name in _CLIENT_ENVIRONMENT_NAMES
            if name in os.environ
        }
    return {k: v for k, v in os.environ.items() if not _local_denied(k)}


def _log_skipped_reserved(names: set[str]) -> None:
    if names:
        # Names only, never values.
        logger.warning(
            "compose: skipped client-reserved names: %s", ", ".join(sorted(names))
        )


def _agent_setting_compose_also_reads(name: str) -> bool:
    """A setting intake admits as the agent's own (a proxy, CA bundle or locale) that Compose
    also reads for itself under the same name."""
    return (
        client_name_reserved(name)
        and not tool_credential_name(name)
        and not agent_value_name_reserved(name)
    )


def skipped_setting_names(environment: ProvisionedEnvironment) -> list[str]:
    """The job's settings ``_runtime_values`` skips because Compose also reads them: names
    only, for the job's result."""
    if environment.managed:
        # Delivered to the agent's own service instead (``_agent_settings_override``).
        return []
    return sorted(_agent_settings(environment))


def _agent_settings(environment: ProvisionedEnvironment) -> dict[str, str]:
    """The job's own proxy, CA bundle and locale values, which Compose also reads for itself."""
    values: dict[str, str] = {}
    for name in environment.runtime_configuration_names:
        if not _agent_setting_compose_also_reads(name):
            continue
        value = runtime_configuration_value(name).strip()
        if value:
            values[name] = value
    return values


def _delivered_agent_settings(environment: ProvisionedEnvironment) -> set[str]:
    """The names ``_agent_settings_override`` hands to the agent's own service: not skipped."""
    return set(_agent_settings(environment)) if environment.managed else set()


def _agent_settings_override(
    environment: ProvisionedEnvironment, service: str
) -> Path | None:
    """For a service file the kit wrote, a private override giving the agent's service its
    proxy, CA bundle and locale values as that service's own ``env_file``.

    A service ``env_file`` reaches only that service's container: unlike the project
    ``--env-file``, Compose doesn't take it into its own environment or that of anything it
    starts, on either Compose version the sandbox carries. Only the agent's service names it,
    and only the ``run`` that starts the agent is given the override, never ``config``, which
    would print the values. Both files are 0600 in a private job directory that the caller
    removes, and that ``stop`` sweeps if a worker dies first. A customer's own Compose file
    gets none: only they know which service a proxy or locale is for, so those values are
    skipped and named."""
    if not environment.managed:
        return None
    values = _agent_settings(environment)
    if not values:
        return None
    directory = Path(
        tempfile.mkdtemp(prefix=_job_directory_prefix(environment.project))
    )
    try:
        descriptor, settings_file = tempfile.mkstemp(dir=directory)
        _write_env_file(descriptor, values)
        descriptor, override = tempfile.mkstemp(dir=directory, suffix=".json")
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump({"services": {service: {"env_file": [settings_file]}}}, handle)
    except BaseException:
        _remove_job_directory(directory)
        raise
    return Path(override)


def _runtime_values(
    environment: ProvisionedEnvironment, skipped: set[str] | None = None
) -> dict[str, str]:
    """The job's own values for the names it declared, minus names it may not set.

    A proxy, CA bundle or locale setting is skipped, as it was before kit #337: Compose reads
    the same names for itself, and passing them would steer the tool, not the agent. The skip
    is logged and recorded in the job's result (``skipped_setting_names``) until the value can
    go to the agent's own service."""
    values: dict[str, str] = {}
    under_sandbox = _under_sandbox()
    for name in environment.runtime_configuration_names:
        value = runtime_configuration_value(name).strip()
        if not value:
            continue
        if client_name_reserved(name) and not tool_credential_name(name):
            if skipped is not None:
                skipped.add(name)
            continue
        if not under_sandbox and _local_denied(name):
            continue
        values[name] = value
    return values


def _compose_values(
    environment: ProvisionedEnvironment,
    process_overrides: dict[str, str] | None = None,
) -> dict[str, str]:
    """Everything Compose may interpolate, in order, later winning.

    The job's runtime values come first, so a job's own value never overrides a name ALK owns
    (the managed ``HARNESS_*_PORT`` names are what ALK's generated files interpolate). Then the
    ports Docker allocated. Then the per-call overrides: explicit ALK endpoint and
    credential-path substitutions are the final authority, and applying a job's value after them
    would silently restore development hostnames at the point Compose starts the runtime.
    """
    skipped: set[str] = set()
    values = _runtime_values(environment, skipped)
    for layer in (environment.port_variables, process_overrides or {}):
        for name, value in layer.items():
            if client_name_reserved(name):
                skipped.add(name)
            else:
                values[name] = value
    _log_skipped_reserved(skipped - _delivered_agent_settings(environment))
    return values


def _compose_environment(values: dict[str, str]) -> dict[str, str]:
    """Compose's own process environment: the branch base, minus anything the job file holds.

    On a bare CLI run the shell can share a name with a job value; the process environment would
    beat the file, so those names are taken out of it.
    """
    base = _compose_base()
    if _under_sandbox():
        return base
    return {k: v for k, v in base.items() if k not in values}


def _job_directory_prefix(project: str) -> str:
    """The job file's directory prefix: the project, then ``.``, which a project name never holds."""
    return f"alk-compose-env-{project}."


def _remove_job_directory(directory: Path) -> None:
    """Remove a job directory, which holds the job's values; a part that won't go is logged by
    path and error type, never by content, and the removal carries on."""

    def failed(_function, path, error) -> None:
        if isinstance(error, tuple):  # onerror's (type, value, traceback)
            error = error[1]
        if isinstance(error, FileNotFoundError):
            return  # already gone
        logger.warning(
            "compose: could not remove job env path %s: %s", path, type(error).__name__
        )

    if sys.version_info >= (3, 12):
        shutil.rmtree(directory, onexc=failed)
    else:
        shutil.rmtree(directory, onerror=failed)


def _remove_leftover_job_directories(project: str) -> None:
    """Remove the job directories a killed worker left behind for this project (and no other)."""
    pattern = f"{glob.escape(_job_directory_prefix(project))}*"
    for leftover in Path(tempfile.gettempdir()).glob(pattern):
        _remove_job_directory(leftover)


def _repository_env_file_usable(
    dotenv: Path, environment: ProvisionedEnvironment
) -> bool:
    """True for a regular ``.env`` that is not a link and resolves inside the source.

    A link (or a compose directory that is one) could hand Compose any file on the host, and
    Compose repeats the offending line in its error text. Only the path is ever logged.
    """
    if not os.path.lexists(dotenv) or dotenv.is_dir():
        return False
    try:
        inside = dotenv.resolve().is_relative_to(Path(environment.source).resolve())
    except (OSError, RuntimeError):
        inside = False
    if dotenv.is_file() and not dotenv.is_symlink() and inside:
        return True
    logger.warning(
        "compose: skipped repository env file that is not a regular file inside the source: %s",
        dotenv,
    )
    return False


def _write_env_file(fd: int, values: dict[str, str]) -> None:
    """Write ``NAME="value"`` lines through ``fd`` (from ``mkstemp``: 0600, created exclusively)."""
    with os.fdopen(fd, "w", encoding="utf-8", errors="surrogateescape") as handle:
        for name, value in values.items():
            if not _ENV_FILE_NAME.match(name):
                logger.warning("compose: skipped invalid env file name: %r", name)
                continue
            escaped = (
                value.replace("\\", "\\\\")
                .replace('"', '\\"')
                .replace("$", "\\$")
                .replace("\n", "\\n")
            )
            handle.write(f'{name}="{escaped}"\n')


def _run(
    environment: ProvisionedEnvironment,
    *arguments: str,
    check: bool = True,
    timeout: int = 900,
    process_overrides: dict[str, str] | None = None,
    teardown: bool = False,
    config_text: str | None = None,
    extra_files: tuple[str, ...] = (),
) -> str:
    """Run one ``docker compose`` call.

    Runtime credentials are inherited by Compose from the job env file and selected with
    ``--env NAME``. They must never be serialized into argv, where error messages and host
    process listings expose them. ``teardown`` tears the project down by name with no file at all:
    nothing is parsed, so nothing is interpolated and no job value is needed. ``config_text``
    is a render already checked by ``_validate_compose_security``; Compose reads it from stdin
    instead of reading the project's files again.
    """
    if teardown:
        values: dict[str, str] = {}
        process_env = {
            k: v for k, v in _compose_base().items() if not k.startswith("COMPOSE_")
        }
    else:
        values = _compose_values(environment, process_overrides)
        process_env = _compose_environment(values)
    if _under_sandbox():
        # Compose copies ``COMPOSE_*`` from a repository ``.env`` into its own settings, and the
        # legacy sandbox Compose would then start git (or fetch an OCI artifact) for a remote
        # include with the worker's environment. The process environment beats every env file,
        # so the switches are set here.
        process_env.update(_REMOTE_INCLUDES_OFF)
    # The file lives in the controller's own private temp directory: never under the source, and
    # never in the world or artifact directory (a cancel SIGTERMs the worker and skips ``finally``,
    # and the world directory is an artifact that is copied for review).
    job_directory: str | None = None
    # Teardown reads no file, so it runs from an empty directory: Compose then has no repository
    # ``.env`` to pick up by itself.
    working_directory = environment.source
    teardown_directory: str | None = None

    def execute(command: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            command,
            cwd=working_directory,
            env=process_env,
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
            input=config_text,
        )

    try:
        if teardown:
            teardown_directory = tempfile.mkdtemp(prefix="alk-compose-down-")
            working_directory = teardown_directory
            command = [
                "docker",
                "compose",
                "--project-name",
                environment.project,
                *arguments,
            ]
        else:
            job_directory = tempfile.mkdtemp(
                prefix=_job_directory_prefix(environment.project)
            )
            descriptor, job_file = tempfile.mkstemp(dir=job_directory)
            _write_env_file(descriptor, values)
            if config_text is not None:
                # Run exactly the rendering that was validated. Reading the files again would let
                # a change made after the check, by the job itself, reach Compose unchecked.
                files = ["--project-directory", environment.source, "--file", "-"]
            else:
                files = ["--file", environment.compose_file]
                if environment.compose_override_file:
                    files.extend(("--file", environment.compose_override_file))
            # Files the kit wrote itself, never the job, so they are not part of the check.
            for path in extra_files:
                files.extend(("--file", path))
            # Giving Compose an explicit --env-file stops it reading the repository's ``.env`` by
            # itself, so that file goes first (as today, now explicit) and the job file, which
            # wins, after it. A ``.env`` directory would break an explicit --env-file.
            dotenv = (Path(environment.source) / environment.compose_file).parent / ".env"
            env_files = (
                [str(dotenv)]
                if _repository_env_file_usable(dotenv, environment)
                else []
            )
            env_files.append(job_file)
            command = [
                "docker",
                "compose",
                *files,
                "--project-name",
                environment.project,
                *(argument for path in env_files for argument in ("--env-file", path)),
                *arguments,
            ]
        try:
            completed = execute(command)
        except FileNotFoundError as exc:
            raise ProvisionError("Docker is not installed or is not on PATH") from exc
        except subprocess.TimeoutExpired as exc:
            raise ProvisionError(f"environment command timed out after {timeout}s") from exc
        output = ((completed.stdout or "") + (completed.stderr or "")).strip()
        if (
            completed.returncode
            and "all predefined address pools have been fully subnetted" in output
        ):
            # Interrupted local runs can leave empty Compose networks behind even after their
            # containers and volumes are gone. After enough runs Docker cannot allocate another
            # subnet and every otherwise valid environment becomes unrunnable. Reclaim only
            # empty, ALK-owned networks, never customer/platform networks or a network with a
            # container.
            if _remove_unused_harness_networks(exclude_project=environment.project):
                completed = execute(command)
                output = ((completed.stdout or "") + (completed.stderr or "")).strip()
        if check and completed.returncode:
            if _under_sandbox() and _GIT_REMOTE_DISABLED in output:
                raise ProvisionError(
                    "the compose file uses a git include, which is not allowed in a hosted run"
                )
            if _under_sandbox() and all(
                part in output for part in _ENV_FILE_PARSE_ERROR
            ):
                # An included project's own env file is read by Compose whatever is passed, and
                # Compose echoes the line it cannot parse, so show no output at all.
                raise ProvisionError(
                    "an env file in the project could not be read by Compose"
                )
            shown = _command_failure_output(output)
            raise ProvisionError(
                f"{' '.join(command)} failed ({completed.returncode}): {shown}"
            )
        # Callers parse what Compose prints (JSON, a port, container ids). A warning on stderr
        # (an obsolete ``version`` key) follows the data and would break that parse, so stderr is
        # kept for the error messages above only.
        return (completed.stdout or "").strip()
    finally:
        for directory in (job_directory, teardown_directory):
            if directory is not None:
                _remove_job_directory(Path(directory))


def _start_managed_services(
    environment: ProvisionedEnvironment, services: list[str], *, build: bool = True
) -> None:
    """Start dependencies, retrying one clean boot for harness-owned stacks only."""
    attempts = 2 if environment.managed else 1
    for attempt in range(attempts):
        try:
            # Managed dependencies are independent. Starting heavyweight brokers and object
            # stores in one burst can exhaust a local/hosted sandbox's process budget even when
            # its steady-state capacity is sufficient. Admit each service to readiness before
            # starting the next; submitted Compose retains its own native dependency graph.
            groups = (
                ([service] for service in services)
                if environment.managed
                else [services]
            )
            for group in groups:
                _run(
                    environment,
                    "up",
                    "--detach",
                    "--build" if build else "--no-build",
                    "--wait",
                    *group,
                )
            return
        except ProvisionError as exc:
            detail = str(exc).lower()
            transient_boot = " exited (" in detail or "unhealthy" in detail
            if attempt + 1 >= attempts or not transient_boot:
                raise
            # A retry starts from a genuinely clean state. Reusing a partially initialized
            # broker/database volume makes the second attempt neither isolated nor diagnostic.
            _run(
                environment,
                "down",
                "--volumes",
                "--remove-orphans",
                check=False,
                timeout=120,
            )


_TRANSIENT_BUILD_FAILURES = (
    "unexpected eof",
    "tls handshake timeout",
    "i/o timeout",
    "connection reset by peer",
    "temporary failure in name resolution",
    "no such host",
    "502 bad gateway",
    "503 service unavailable",
    "429 too many requests",
)


def _build_runtime(environment: ProvisionedEnvironment) -> None:
    """Build the submitted image with bounded retries for registry transport failures.

    Repository and dependency-resolution failures remain deterministic and surface immediately.
    A public registry can fail before BuildKit receives a base-image manifest; replaying that
    side-effect-free build is safe and should not force a complete platform-job resubmission.
    """
    attempts = 3
    for attempt in range(1, attempts + 1):
        try:
            _run(environment, "build", *environment.runtime_services)
            return
        except ProvisionError as exc:
            transient = any(
                marker in str(exc).lower() for marker in _TRANSIENT_BUILD_FAILURES
            )
            if not transient or attempt == attempts:
                raise
            time.sleep(2 ** (attempt - 1))


def _command_failure_output(output: str, *, limit: int = 16_000) -> str:
    """Keep actionable build context without putting megabytes of logs into job state/UI."""
    if not output:
        return "no output"
    if len(output) <= limit:
        return output
    head_size = min(2000, max(1, limit // 4))
    head = output[:head_size]
    tail = output[-(limit - len(head)) :]
    omitted = len(output) - len(head) - len(tail)
    return f"{head}\n... {omitted} characters omitted ...\n{tail}"


# Added by ``_config`` to the render it returns: the ``env_file`` paths of each service, read
# from a render that does not resolve them. Not a Compose key; it never reaches ``compose run``.
_ENV_FILES_KEY = "x-alk-env-files"


def _config(
    environment: ProvisionedEnvironment,
    process_overrides: dict[str, str] | None = None,
) -> dict[str, Any]:
    # Include opt-in profiles while inspecting. They are not started as infrastructure, but the
    # harness must still discover which service is the submitted agent runtime. Pass the same
    # ``process_overrides`` a later ``compose run`` will use to render the file as it will run.
    rendered = _run(
        environment,
        "--profile",
        "*",
        "config",
        "--format",
        "json",
        timeout=60,
        process_overrides=process_overrides,
    )
    try:
        value = json.loads(rendered)
    except json.JSONDecodeError as exc:
        raise ProvisionError(
            f"Docker Compose returned invalid configuration: {exc}"
        ) from exc
    if not isinstance(value, dict) or not isinstance(value.get("services"), dict):
        raise ProvisionError("Docker Compose configuration has no services")
    # The render above reads every ``env_file`` into ``environment`` and drops the key, so the
    # check could not see which file was read. Render once more with the files left as paths and
    # keep only those. ``--no-env-resolution`` alone does not do this on Compose v2.40 (the files
    # are still read), but together with ``--no-interpolate`` the key survives, merged across
    # ``include`` and ``extends`` and made absolute. Without interpolation a path with a variable
    # stays literal, so the check refuses it. The resolved render stays the one that runs, so
    # the job's own files still reach its container; this key is replaced here, never taken from
    # the submitted file.
    unresolved = _run(
        environment,
        "--profile",
        "*",
        "config",
        "--no-env-resolution",
        "--no-interpolate",
        "--format",
        "json",
        timeout=60,
        process_overrides=process_overrides,
    )
    try:
        paths = json.loads(unresolved)
    except json.JSONDecodeError as exc:
        raise ProvisionError(
            f"Docker Compose returned invalid configuration: {exc}"
        ) from exc
    if not isinstance(paths, dict) or not isinstance(paths.get("services"), dict):
        raise ProvisionError("Docker Compose configuration has no services")
    value[_ENV_FILES_KEY] = {
        str(name): listed
        for name, service in paths["services"].items()
        if isinstance(service, dict)
        and (listed := _env_file_paths(service.get("env_file")))
    }
    return value


def _env_file_paths(entries: Any) -> list[str]:
    """The paths of an ``env_file`` value: a string, or a list of strings and ``path`` entries."""
    if not entries:
        return []
    if not isinstance(entries, list):
        entries = [entries]
    return [
        str(entry.get("path") if isinstance(entry, dict) else entry)
        for entry in entries
    ]


def _started_services(
    config: dict[str, Any], runtime_services: list[str] | None = None
) -> list[str]:
    """Services Compose starts by default; opt-in profile services stay opt-in."""
    runtimes = set(runtime_services or [])
    return sorted(
        name
        for name, service in config["services"].items()
        if _service_starts_by_default(service) and name not in runtimes
    )


def _service_starts_by_default(service: dict[str, Any]) -> bool:
    profiles = [str(value) for value in (service.get("profiles") or [])]
    # Compose treats an explicit empty-string profile as active by default. Dify uses this to
    # make one database/vector backend the default while retaining named alternatives.
    return not profiles or "" in profiles


def _runtime_interface_port(contract: Any | None) -> int | None:
    runtime = getattr(contract, "runtime", None)
    interface = getattr(runtime, "interface", None)
    port = getattr(interface, "port", None)
    return int(port) if port else None


def _service_container_ports(service: dict[str, Any]) -> set[int]:
    ports: set[int] = set()
    for entry in service.get("ports") or []:
        if isinstance(entry, dict) and entry.get("target"):
            ports.add(int(entry["target"]))
        elif isinstance(entry, (str, int)):
            rendered = str(entry).split("/")[0]
            target = rendered.rsplit(":", 1)[-1]
            if target.isdigit():
                ports.add(int(target))
    for entry in service.get("expose") or []:
        rendered = str(entry).split("/")[0]
        if rendered.isdigit():
            ports.add(int(rendered))
    return ports


def _runtime_services(config: dict[str, Any], contract: Any | None = None) -> list[str]:
    """Opt-in services that identify the submitted agent/worker runtime.

    Compose profiles are also commonly used for pgAdmin, dashboards and debugging tools. Treating
    every profiled service as an agent causes the harness to launch infrastructure UIs as if they
    were voice workers. A generated harness runtime is explicit; repository runtimes must carry a
    recognizable agent/worker/bot name.
    """
    profiled = [
        name
        for name, service in config["services"].items()
        if not _service_starts_by_default(service)
    ]
    explicit = [
        name
        for name in profiled
        if "harness-runtime" in (config["services"][name].get("profiles") or [])
    ]
    if explicit:
        return sorted(explicit)
    preferred = [
        name
        for name in profiled
        if any(word in name.lower() for word in ("agent", "worker", "bot"))
    ]
    if preferred:
        return sorted(preferred)
    interface_port = _runtime_interface_port(contract)
    if interface_port is None:
        return []
    candidates = sorted(
        name
        for name, service in config["services"].items()
        if interface_port in _service_container_ports(service)
    )
    if len(candidates) > 1:
        raise ProvisionError(
            f"chat runtime port {interface_port} is exposed by several Compose services: "
            + ", ".join(candidates)
            + "; select one runtime component explicitly"
        )
    return candidates


_NETWORK_HINT = (
    "; declare networks in this file without external or name, and use network_mode only "
    "as none or service:<a service in this file>"
)


# The Docker socket, the containerd socket and every directory that holds one: a bind of any of
# them hands the container a daemon, which undoes every rule below. A rootless daemon's socket
# is ``/run/user/<uid>/docker.sock`` and Docker Desktop's is under ``~/.docker/run``.
_DOCKER_SOCKET_AND_PARENTS = frozenset(
    {
        "/",
        "/run",
        "/var",
        "/var/run",
        "/var/run/docker.sock",
        "/run/docker.sock",
        "/run/user",
        "/run/containerd",
        "/run/containerd/containerd.sock",
    }
)
_ROOTLESS_SOCKET = re.compile(r"^/run/user(/[^/]+(/docker\.sock)?)?$")


def _docker_socket_paths() -> frozenset[str]:
    """The literal set, the user's Desktop socket folder, and what each resolves to on this host
    (``/var/run`` is a link)."""
    home = os.path.expanduser("~")
    named = _DOCKER_SOCKET_AND_PARENTS | {
        posixpath.join(home, ".docker/run"),
        posixpath.join(home, ".docker/run/docker.sock"),
    }
    return named | {os.path.realpath(path) for path in named}


def _is_daemon_socket_path(path: str) -> bool:
    # ``/var/run`` is ``/run`` on a Linux host, so read both spellings of the same place.
    lexical = re.sub(r"^/var/run(?=/|$)", "/run", path)
    return (
        path in _docker_socket_paths()
        or lexical in _docker_socket_paths()
        or bool(_ROOTLESS_SOCKET.match(lexical))
    )


def _mounts_docker_socket(volume: Any, root: str | None = None) -> bool:
    """True for a bind (long or short form) whose source, once resolved, is the socket or a parent.

    The runner resolves the source on the host before Docker mounts it, so a link in the job's
    own folder that points at the socket mounts the socket: compare the real path as well.
    ``root`` is the job's source; a relative source is read from there.
    """
    if isinstance(volume, dict):
        if str(volume.get("type") or "bind") != "bind":
            return False
        source = str(volume.get("source") or "")
    else:
        text = str(volume)
        if "docker.sock:" in text:
            return True
        source = text.split(":", 1)[0]
    if not source.startswith("/"):
        if root is None or not source:
            return False
        source = posixpath.join(root, source)
    return any(
        _is_daemon_socket_path(posixpath.normpath(re.sub(r"/{2,}", "/", path)))
        for path in (source, os.path.realpath(source))
    )


# Deny by default: a service field this list does not name is refused, so a field added to
# Compose later cannot reach the host unnoticed. Keys the function value-checks below
# (network_mode, pid, ipc, uts, userns_mode, cgroup, volumes_from, security_opt, build, deploy,
# logging, volumes, env_file, post_start, pre_stop) are listed; privileged and devices are refused
# outright and are not.
_ALLOWED_SERVICE_FIELDS = frozenset(
    {
        "image", "platform", "build", "command", "entrypoint", "environment", "env_file",
        "working_dir", "user", "group_add", "depends_on", "healthcheck", "volumes", "ports",
        "expose", "restart", "init", "stop_grace_period", "stop_signal", "read_only", "tmpfs",
        "shm_size", "ulimits", "mem_limit", "mem_reservation", "memswap_limit",
        "mem_swappiness", "cpus", "cpu_shares", "cpu_quota", "cpu_period", "cpuset",
        "pids_limit", "networks", "hostname", "domainname", "mac_address", "dns", "dns_opt",
        "dns_search", "labels", "annotations", "logging", "extra_hosts", "container_name",
        "deploy", "cap_drop", "profiles", "links", "scale", "pull_policy", "tty",
        "stdin_open", "post_start", "pre_stop", "attach", "develop", "network_mode", "pid", "ipc",
        "uts", "userns_mode", "cgroup", "volumes_from", "security_opt",
        "blkio_config", "cpu_count", "cpu_percent", "cpu_rt_runtime", "cpu_rt_period",
    }
)  # fmt: skip


# Compose's ``build`` fields. A name not here is refused; the ones that read the host or the
# network are value-checked in ``_build_violations``.
_ALLOWED_BUILD_FIELDS = frozenset(
    {
        "context", "dockerfile", "dockerfile_inline", "target", "args", "network", "labels",
        "platforms", "tags", "pull", "no_cache", "shm_size", "ulimits", "extra_hosts",
        "additional_contexts", "cache_from", "cache_to", "secrets", "ssh", "privileged",
        "entitlements", "provenance", "sbom",
    }
)  # fmt: skip


def _inside_source(path: Any, roots: tuple[str, ...], base: str | None = None) -> bool:
    """True when ``path`` resolves inside one of the job's folders (its source, then the folder of
    its compose file). A relative path is read from ``base``, a folder of the first root. A URL is
    never inside, and with no folder given nothing absolute is."""
    text = str(path)
    if not text or "://" in text or text.startswith("git@"):
        return False
    anchor = roots[0] if roots else "/.alk-no-source"
    candidate = os.path.realpath(
        posixpath.normpath(posixpath.join(anchor, base or "", text))
    )
    for top in map(os.path.realpath, roots or (anchor,)):
        if candidate == top or candidate.startswith(top.rstrip("/") + "/"):
            return True
    return False


def _cache_path_is_outside(entry: Any, key: str, roots: tuple[str, ...]) -> bool:
    """A ``type=local`` cache entry reads (``src``) or writes (``dest``) a path on the host."""
    if isinstance(entry, dict):
        fields = {str(name): str(value) for name, value in entry.items()}
    else:
        fields = dict(
            part.split("=", 1) for part in str(entry).split(",") if "=" in part
        )
    if fields.get("type") != "local":
        return False
    return not _inside_source(fields.get(key, ""), roots)


def _build_violations(
    name: str, build: Any, config: dict[str, Any], roots: tuple[str, ...]
) -> list[str]:
    """Refuse a ``build`` that reads the host into the image or hands the image the host."""
    if isinstance(build, str):
        build = {"context": build}
    if not isinstance(build, dict):
        return []
    found = [
        f"{name}: build field {field} is not allowed"
        for field in sorted(str(key) for key in build)
        if field not in _ALLOWED_BUILD_FIELDS and not field.startswith("x-")
    ]
    context = str(build.get("context") or ".")
    if not _inside_source(context, roots):
        found.append(f"{name}: build.context")
    elif build.get("dockerfile") and not _inside_source(
        build["dockerfile"], roots, base=context
    ):
        found.append(f"{name}: build.dockerfile")
    contexts = build.get("additional_contexts") or {}
    if isinstance(contexts, list):
        contexts = dict(
            str(item).split("=", 1) for item in contexts if "=" in str(item)
        )
    for value in contexts.values() if isinstance(contexts, dict) else [""]:
        # Another service's image or a registry image is not the host.
        if str(value).startswith(("service:", "docker-image://")):
            continue
        if not _inside_source(value, roots):
            found.append(f"{name}: build.additional_contexts")
            break
    if build.get("ssh"):
        found.append(f"{name}: build.ssh")
    defined = config.get("secrets") or {}
    for entry in build.get("secrets") or []:
        reference = entry.get("source") if isinstance(entry, dict) else entry
        spec = defined.get(str(reference)) if isinstance(defined, dict) else None
        # A secret from the harness's environment or from a host file outside the source would
        # be readable from a RUN step.
        if (
            not isinstance(spec, dict)
            or spec.get("environment")
            or not spec.get("file")
            or not _inside_source(spec["file"], roots)
        ):
            found.append(f"{name}: build.secrets")
            break
    for key, path_key in (("cache_from", "src"), ("cache_to", "dest")):
        entries = build.get(key) or []
        if isinstance(entries, (str, dict)):
            entries = [entries]
        if any(_cache_path_is_outside(entry, path_key, roots) for entry in entries):
            found.append(f"{name}: build.{key}")
    return found


_HARDENING_SECURITY_OPTIONS = frozenset(
    {"no-new-privileges:true", "no-new-privileges=true"}
)
_ALLOWED_DEPLOY_FIELDS = frozenset(
    {
        "mode", "replicas", "labels", "update_config", "rollback_config", "restart_policy",
        "placement", "endpoint_mode", "resources",
    }
)  # fmt: skip
_LOCAL_LOGGING_DRIVERS = frozenset({"", "json-file", "local", "none"})


def _deploy_violations(name: str, deploy: Any) -> list[str]:
    """Check ``deploy`` as nested keys. ``resources.reservations.devices`` is how a service asks
    for a GPU (a host device), so it is refused as ``devices`` is."""
    if not isinstance(deploy, dict):
        return []
    found = [
        f"{name}: deploy field {field} is not allowed"
        for field in sorted(str(key) for key in deploy)
        if field not in _ALLOWED_DEPLOY_FIELDS and not field.startswith("x-")
    ]
    resources = deploy.get("resources") or {}
    if not isinstance(resources, dict):
        return found
    allowed = {"limits": {"cpus", "memory", "pids"}, "reservations": {"cpus", "memory"}}
    for key in sorted(str(key) for key in resources):
        if key not in allowed:
            found.append(f"{name}: deploy.resources field {key} is not allowed")
            continue
        section = resources[key] or {}
        if not isinstance(section, dict):
            continue
        if key == "reservations" and section.get("devices"):
            found.append(f"{name}: host devices")
        found.extend(
            f"{name}: deploy.resources.{key} field {field} is not allowed"
            for field in sorted(str(item) for item in section)
            if field not in allowed[key] | {"devices"} and not field.startswith("x-")
        )
    return found


_ALLOWED_HOOK_FIELDS = frozenset(
    {"command", "user", "working_dir", "environment", "privileged"}
)


def _volume_options_are_private(options: Any) -> bool:
    """True for no options, or a tmpfs volume: the only ``local`` options that stay in memory."""
    if not options:
        return True
    if not isinstance(options, dict) or set(options) - {"type", "device", "o"}:
        return False
    mount_options = {part.strip() for part in str(options.get("o") or "").split(",")}
    return (
        str(options.get("type") or "") == "tmpfs"
        and str(options.get("device") or "tmpfs") == "tmpfs"
        and not mount_options & {"bind", "rbind"}
    )


def _source_roots(environment: ProvisionedEnvironment) -> tuple[str, str]:
    """The folders a job's own paths may point into: its source and the folder of the Compose
    file it runs (a generated runtime keeps its build context beside that file, not in the source)."""
    return (environment.source, str(Path(environment.compose_file).parent))


def _validate_compose_security(
    config: dict[str, Any],
    source: str | os.PathLike[str] | Sequence[str | os.PathLike[str]] | None = None,
) -> None:
    """Reject host-escape primitives before any submitted container is created.

    Messages carry a category and the file's own service/network keys, never a rendered value:
    the config is interpolated with the environment and uploaded runtime values.
    """
    violations: list[str] = []
    network_rule_failed = False
    services = config["services"]
    # The job's own folders, for the rules that compare a path with them. Without any, only an
    # absolute path can be judged, and a rule that needs a folder treats that as outside.
    if source is None:
        roots: tuple[str, ...] = ()
    elif isinstance(source, (str, os.PathLike)):
        roots = (os.fspath(source),)
    else:
        roots = tuple(os.fspath(item) for item in source)
    root = roots[0] if roots else None
    for name, service in services.items():
        if service.get("privileged"):
            violations.append(f"{name}: privileged")
        mode = str(service.get("network_mode") or "")
        # Docker reads any other string, in any case, as the name of a network to join.
        if mode and mode != "none":
            if not (
                mode.startswith("service:") and mode[len("service:") :] in services
            ):
                violations.append(
                    f"{name}: network_mode=host"
                    if mode.lower() == "host"
                    else f"{name}: network_mode outside the project"
                )
                network_rule_failed = True
        for key, extra in (("pid", ()), ("ipc", ("none", "private", "shareable"))):
            value = str(service.get(key) or "")
            if not value or value in extra:
                continue
            if value.startswith("service:") and value[len("service:") :] in services:
                continue
            violations.append(
                f"{name}: {key}=host"
                if value.lower() == "host"
                else f"{name}: {key} outside the project"
            )
        # Host namespaces: Compose's only other value is "host" (any case); a name is not read.
        for key in ("uts", "userns_mode", "cgroup"):
            value = str(service.get(key) or "")
            if value and value != "private":
                violations.append(f"{name}: {key} outside the project")
        for entry in service.get("volumes_from") or []:
            source = str(entry)
            if source.startswith("container:"):
                violations.append(f"{name}: volumes_from outside the project")
                continue
            for suffix in (":ro", ":rw"):
                if source.endswith(suffix):
                    source = source[: -len(suffix)]
                    break
            if source not in services:
                violations.append(f"{name}: volumes_from outside the project")
        build = service.get("build")
        if isinstance(build, dict):
            if str(build.get("network") or "") not in {"", "default", "none"}:
                violations.append(f"{name}: build.network")
                network_rule_failed = True
            if build.get("privileged"):
                violations.append(f"{name}: build.privileged")
            if build.get("entitlements"):
                violations.append(f"{name}: build.entitlements")
        violations.extend(_build_violations(name, build, config, roots))
        if service.get("devices"):
            violations.append(f"{name}: host devices")
        # Hardening only: ``seccomp=unconfined``, ``apparmor=unconfined`` or ``label=disable``
        # would switch the container's confinement off.
        security = service.get("security_opt") or []
        if not isinstance(security, list) or any(
            str(value) not in _HARDENING_SECURITY_OPTIONS for value in security
        ):
            violations.append(f"{name}: security_opt")
        violations.extend(_deploy_violations(name, service.get("deploy")))
        # Any other logging driver makes the daemon dial out from the host's network namespace
        # (syslog, fluentd, gelf) or send with the daemon's own credentials (awslogs).
        logging = service.get("logging")
        if isinstance(logging, dict) and str(logging.get("driver") or "") not in (
            _LOCAL_LOGGING_DRIVERS
        ):
            violations.append(f"{name}: logging driver")
        # A dotenv file is read into the container's environment: only the job's own are its to read.
        env_files = _env_file_paths(service.get("env_file")) + _env_file_paths(
            (config.get(_ENV_FILES_KEY) or {}).get(name)
        )
        if any("$" in path for path in env_files):
            violations.append(f"{name}: env_file path with a variable")
        elif any(not _inside_source(path, roots) for path in env_files):
            violations.append(f"{name}: env_file outside the project")
        # A lifecycle hook is an exec in the service's container. ``privileged`` gives it every
        # capability with no seccomp or AppArmor profile, which the service's own flag refuses.
        # ``user`` and ``environment`` stay inside the container and are accepted as on the service.
        for hook_key in ("post_start", "pre_stop"):
            for hook in service.get(hook_key) or []:
                if not isinstance(hook, dict):
                    continue
                if hook.get("privileged"):
                    violations.append(f"{name}: {hook_key} privileged")
                violations.extend(
                    f"{name}: {hook_key} field {field} is not allowed"
                    for field in sorted(str(key) for key in hook)
                    if field not in _ALLOWED_HOOK_FIELDS and not field.startswith("x-")
                )
        for key in sorted(str(key) for key in service):
            if key in _ALLOWED_SERVICE_FIELDS or key.startswith("x-"):
                continue
            if key in ("privileged", "devices") and service.get(key):
                continue  # already reported above
            violations.append(f"{name}: field {key} is not allowed")
        for volume in service.get("volumes") or []:
            if _mounts_docker_socket(volume, root):
                violations.append(f"{name}: Docker socket mount")
            # ``image`` mounts another image's root filesystem; ``npipe`` and ``cluster`` are
            # not Linux mounts. Compose's own default for a long entry is ``volume`` or ``bind``.
            if isinstance(volume, dict) and str(volume.get("type") or "bind") not in {
                "bind",
                "volume",
                "tmpfs",
            }:
                violations.append(f"{name}: volume type")
    project = str(config.get("name") or "")
    for key, spec in (config.get("volumes") or {}).items():
        if not isinstance(spec, dict):
            continue
        # A named volume is only the job's own while it is created under the job's project and
        # driven by ``local`` without options: ``o=bind`` with a ``device`` is a host bind, and
        # a ``subpath`` of it reaches anything below that device.
        if spec.get("external"):
            violations.append(f"volume {key}: external")
        declared = spec.get("name")
        if declared and declared != f"{project}_{key}":
            violations.append(f"volume {key}: named outside the project")
        if str(spec.get("driver") or "") not in {"", "local"}:
            violations.append(f"volume {key}: driver")
        if not _volume_options_are_private(spec.get("driver_opts")):
            violations.append(f"volume {key}: driver_opts")
    for key, spec in (config.get("networks") or {}).items():
        if not isinstance(spec, dict):
            continue
        if spec.get("external"):
            violations.append(f"network {key}: external")
            network_rule_failed = True
        declared = spec.get("name")
        if declared and declared != f"{project}_{key}":
            violations.append(f"network {key}: named outside the project")
            network_rule_failed = True
        if str(spec.get("driver") or "") not in {"", "bridge"}:
            violations.append(f"network {key}: driver")
            network_rule_failed = True
        if spec.get("driver_opts"):
            violations.append(f"network {key}: driver_opts")
            network_rule_failed = True
    if violations:
        raise ProvisionError(
            "submitted Compose requests forbidden host access: "
            + ", ".join(violations)
            + (_NETWORK_HINT if network_rule_failed else "")
        )


def _write_port_override(
    destination: Path,
    environment: ProvisionedEnvironment,
    config: dict[str, Any],
) -> None:
    """Replace every fixed published port with a job-owned port.

    Environment variables cover only repositories that deliberately parameterise their Compose
    ports.  Most repositories publish constants, which collide as soon as two jobs overlap.  A
    generated Compose override makes isolation universal while leaving container ports intact.
    """
    services: list[tuple[str, list[dict[str, Any]], bool]] = []
    bind_host = os.environ.get("ALK_DOCKER_BIND_HOST", "").strip() or (
        "127.0.0.1" if _published_host() == "127.0.0.1" else "0.0.0.0"
    )
    for name, service in config["services"].items():
        # Compose excludes profiled services unless that profile is explicitly enabled. Do not
        # allocate ports for dormant TURN/admin/debug services; doing so can exhaust a runner's
        # ephemeral port range before the selected environment even starts.
        if not _service_starts_by_default(service):
            continue
        ports: list[dict[str, Any]] = []
        for item in service.get("ports") or []:
            target = int(item.get("target") or 0)
            if not target:
                continue
            # Every published port, a variable one too: Docker picks the host port on the kit's
            # bind host, and _published_port reads it back. A fixed 0.0.0.0:2375 beside a
            # variable port on the same target can't slip through.
            ports.append(
                {
                    "target": target,
                    # Let Docker reserve an available port in the same atomic
                    # operation that creates the container. Preselecting a
                    # supposedly free port races concurrent worlds.
                    "published": "0",
                    "host_ip": bind_host,
                    "protocol": str(item.get("protocol") or "tcp"),
                }
            )
        fixed_container_name = bool(str(service.get("container_name") or "").strip())
        if ports or fixed_container_name:
            services.append((name, ports, fixed_container_name))
    reset_env_files = _missing_env_file_services(Path(environment.compose_file))
    if not services and not reset_env_files:
        return
    lines = ["services:"]
    # One entry per service: a service with both a missing env file and published ports would
    # otherwise appear twice, which is not a valid mapping.
    by_name = {name: (ports, fixed) for name, ports, fixed in services}
    for name in sorted({*reset_env_files, *by_name}):
        ports, fixed_container_name = by_name.get(name, ([], False))
        lines.append(f"  {json.dumps(name)}:")
        if name in reset_env_files:
            lines.append("    env_file: !reset []")
        if fixed_container_name:
            # A submitted container_name bypasses Compose project scoping and collides across
            # concurrent jobs. Compose's reset tag restores its normal project-owned name.
            lines.append("    container_name: !reset null")
        if ports:
            lines.append("    ports: !override")
            for item in ports:
                lines.extend(
                    (
                        f"      - target: {item['target']}",
                        f"        published: {json.dumps(item['published'])}",
                        f"        host_ip: {json.dumps(item['host_ip'])}",
                        f"        protocol: {item['protocol']}",
                    )
                )
    destination.mkdir(parents=True, exist_ok=True)
    target = destination / "compose.harness.override.yaml"
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")
    environment.compose_override_file = str(target.resolve())


def _missing_env_file_services(compose: Path) -> list[str]:
    """Find services whose repository-local dotenv file is absent.

    Hosted uploads intentionally exclude secret dotenv files. Compose otherwise refuses even to
    render a service whose ``env_file`` is absent. The generated override removes only that file
    reference; job-scoped uploaded values are injected separately at the process/container
    boundary and are never written into the checkout or artifacts.
    """
    try:
        document = yaml.safe_load(compose.read_text(encoding="utf-8")) or {}
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return []
    services = document.get("services") if isinstance(document, dict) else None
    if not isinstance(services, dict):
        return []
    missing: list[str] = []
    for name, service in services.items():
        if not isinstance(service, dict) or not service.get("env_file"):
            continue
        entries = service["env_file"]
        if not isinstance(entries, list):
            entries = [entries]
        paths = [
            str(item.get("path") if isinstance(item, dict) else item)
            for item in entries
        ]
        if any(path and not (compose.parent / path).is_file() for path in paths):
            missing.append(str(name))
    return sorted(missing)


def _write_initial_env_file_override(
    destination: Path, environment: ProvisionedEnvironment
) -> None:
    """Make a submitted Compose model renderable before port inspection."""
    services = _missing_env_file_services(Path(environment.compose_file))
    if not services:
        return
    destination.mkdir(parents=True, exist_ok=True)
    target = destination / "compose.harness.override.yaml"
    lines = ["services:"]
    for name in services:
        lines.extend((f"  {json.dumps(name)}:", "    env_file: !reset []"))
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")
    environment.compose_override_file = str(target.resolve())


def _refresh_compose_ports(
    destination: Path, environment: ProvisionedEnvironment
) -> dict[str, Any]:
    """Render the submitted stack with a newly allocated host-port set."""
    environment.port_variables = port_variables(Path(environment.compose_file))
    environment.compose_override_file = None
    _write_initial_env_file_override(destination, environment)
    config = _config(environment)
    _validate_compose_security(config, source=_source_roots(environment))
    _write_port_override(destination, environment, config)
    if environment.compose_override_file:
        config = _config(environment)
        _validate_compose_security(config, source=_source_roots(environment))
    return config


def _published_port(
    environment: ProvisionedEnvironment, service: str, target: int
) -> int:
    shown = _run(environment, "port", service, str(target), timeout=30)
    line = next((line for line in shown.splitlines() if line.strip()), "")
    try:
        return int(line.rsplit(":", 1)[1])
    except (IndexError, ValueError) as exc:
        raise ProvisionError(
            f"could not determine the host port for {service}:{target}: {shown or 'no mapping'}"
        ) from exc


def _url_settings(source: Path) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    ignored = {".git", ".venv", "node_modules", "__pycache__"}
    for path in source.rglob("*"):
        if (
            path.suffix.lower() not in {".py", ".js", ".jsx", ".ts", ".tsx"}
            and path.name != ".env.example"
        ):
            continue
        if any(part in ignored for part in path.parts):
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        for match in _URL_SETTING.finditer(text):
            url = match.group("url") or ""
            if url:
                found.append((match.group("name"), url))
        for pattern in (_JS_URL_SETTING, _DOTENV_URL_SETTING):
            found.extend(
                (match.group("name"), match.group("url"))
                for match in pattern.finditer(text)
            )
    return found


def _declared_configuration_names(source: Path) -> set[str]:
    """Configuration variables the submitted source actually reads or documents."""
    found = {name for name, _ in _url_settings(source)}
    ignored = {".git", ".venv", "node_modules", "__pycache__"}
    for path in source.rglob("*"):
        if (
            path.suffix.lower() not in {".py", ".js", ".jsx", ".ts", ".tsx"}
            and path.name != ".env.example"
        ):
            continue
        if not path.is_file() or any(part in ignored for part in path.parts):
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        found.update(match.group("name") for match in _ENV_NAME.finditer(text))
        if path.name == ".env.example":
            found.update(
                match.group(1)
                for match in re.finditer(r"(?m)^\s*([A-Z][A-Z0-9_]{2,})\s*=", text)
            )
    return found


def _replace_endpoint(value: str, host: str, port: int) -> str:
    parsed = urlsplit(value)
    userinfo = ""
    if parsed.username is not None:
        userinfo = quote(parsed.username, safe="")
        if parsed.password is not None:
            userinfo += ":" + quote(parsed.password, safe="")
        userinfo += "@"
    return urlunsplit(
        (
            parsed.scheme,
            f"{userinfo}{host}:{port}",
            parsed.path,
            parsed.query,
            parsed.fragment,
        )
    )


def _service_endpoints(
    environment: ProvisionedEnvironment, config: dict[str, Any]
) -> list[dict[str, Any]]:
    """Describe every published dependency; unknown images remain usable TCP services."""
    records: list[dict[str, Any]] = []
    for service_name in environment.services:
        service = config["services"][service_name]
        image = str(service.get("image") or "")
        for port in service.get("ports") or []:
            target = int(port.get("target") or 0)
            if not target:
                continue
            configured_host_port = int(port.get("published") or 0)
            try:
                host_port = _published_port(environment, service_name, target)
            except ProvisionError:
                # Primarily useful for provider adapters and dry-run validation. A real started
                # Compose project normally resolves through ``compose port``.
                if not configured_host_port:
                    raise
                host_port = configured_host_port
            profile = profile_for(service_name, image, target)
            records.append(
                {
                    "service": service_name,
                    "kind": profile.kind,
                    "protocol": profile.protocol,
                    "container_port": target,
                    "host_port": host_port,
                    "configured_host_port": configured_host_port,
                    "external_address": address(
                        profile.protocol, _published_host(), host_port
                    ),
                    "internal_address": address(profile.protocol, service_name, target),
                    "configuration_names": list(profile.configuration_names),
                    "readiness_path": profile.readiness_path,
                }
            )
    return records


def _endpoint_ready(endpoint: dict[str, Any], host: str) -> bool:
    """Probe the service protocol when known, falling back to a TCP connection."""
    port = int(endpoint["host_port"])
    protocol = str(endpoint.get("protocol") or "tcp")
    try:
        with socket.create_connection((host, port), timeout=0.75) as connection:
            if protocol == "redis":
                connection.sendall(b"*1\r\n$4\r\nPING\r\n")
                response = connection.recv(128)
                # An authentication challenge is a semantic Redis response and proves the
                # server is ready. Credentials are validated by the submitted agent itself.
                return response.startswith((b"+PONG", b"-NOAUTH"))
            if protocol == "amqp":
                # A listening RabbitMQ socket can appear before the AMQP application is ready.
                # Require the server to answer the protocol header, not merely accept TCP.
                connection.sendall(b"AMQP\x00\x00\x09\x01")
                return bool(connection.recv(128))
            if protocol == "nats":
                # NATS begins every client session with an INFO line once the server can route
                # traffic. This also distinguishes it from an unrelated process on the port.
                return connection.recv(256).startswith(b"INFO ")
    except OSError:
        return False
    readiness_path = str(endpoint.get("readiness_path") or "")
    if readiness_path and protocol in {"clickhouse", "http", "mcp", "s3"}:
        url = f"http://{host}:{port}/{readiness_path.lstrip('/')}"
        try:
            with urllib_request.build_opener(urllib_request.ProxyHandler({})).open(
                url, timeout=1.0
            ) as response:
                response.read(256)
                return 200 <= response.status < 400
        except (OSError, urllib_error.URLError, urllib_error.HTTPError):
            return False
    return True


def _wait_for_endpoints(
    endpoints: list[dict[str, Any]],
    timeout: float = 60.0,
    stability_seconds: float = 2.0,
    *,
    use_internal: bool = False,
) -> None:
    """Require stable protocol readiness, not merely a briefly-open container port."""
    indexed: dict[tuple[str, int], dict[str, Any]] = {}
    for item in endpoints:
        probe = dict(item)
        if use_internal:
            probe["host_port"] = int(item["container_port"])
            probe["probe_host"] = str(item["service"])
        indexed[(str(probe["service"]), int(probe["host_port"]))] = probe
    pending = set(indexed)
    ready_since: dict[tuple[str, int], float] = {}
    deadline = time.monotonic() + timeout
    while pending and time.monotonic() < deadline:
        for endpoint in list(pending):
            probe = indexed[endpoint]
            host = str(probe.get("probe_host") or _published_host())
            if _endpoint_ready(probe, host):
                first_ready = ready_since.setdefault(endpoint, time.monotonic())
                # Protocol services can briefly answer while an init script is about to restart
                # them. A short stability window prevents the first real tool call racing that
                # transition. Unknown TCP services retain the fast generic behavior.
                needs_stability = bool(indexed[endpoint].get("readiness_path")) or str(
                    indexed[endpoint].get("protocol") or ""
                ) in {"amqp", "nats", "redis"}
                if (
                    not needs_stability
                    or time.monotonic() - first_ready >= stability_seconds
                ):
                    pending.remove(endpoint)
            else:
                ready_since.pop(endpoint, None)
        if pending:
            time.sleep(0.2)
    if pending:
        rendered = ", ".join(f"{service}:{port}" for service, port in sorted(pending))
        raise ProvisionError(f"environment endpoints did not become ready: {rendered}")


def _wait_for_environment_endpoints(
    environment: ProvisionedEnvironment,
    timeout: float = 60.0,
    stability_seconds: float = 2.0,
) -> None:
    """Probe over the runner's private network when the runner is containerized."""
    internal = bool(os.environ.get("ALK_RUNNER_CONTAINER", "").strip())
    if internal and environment.services:
        _attach_runner_network(environment)
        _wait_for_endpoints(
            environment.service_endpoints,
            timeout,
            stability_seconds,
            use_internal=True,
        )
        return
    _wait_for_endpoints(environment.service_endpoints, timeout, stability_seconds)


def _overrides(
    environment: ProvisionedEnvironment, config: dict[str, Any]
) -> dict[str, str]:
    """Map declared settings to the equivalent endpoint in this isolated project."""
    endpoints = environment.service_endpoints or _service_endpoints(environment, config)
    source = Path(environment.source)
    names = _declared_configuration_names(source)
    answers: dict[str, str] = {}
    declared = _declared_port_targets(Path(environment.compose_file))
    for variable, default in _url_settings(Path(environment.source)):
        parsed = urlsplit(default)
        try:
            default_port = parsed.port or (443 if parsed.scheme == "https" else 80)
        except ValueError:
            # Cluster DSNs are commonly comma-separated URL lists. They require a topology-aware
            # adapter; one malformed/specialized declaration must not abort environment creation.
            continue
        expected_target = declared.get(default_port)
        match = next(
            (
                item
                for item in endpoints
                if item["host_port"] == default_port
                or item["configured_host_port"] == default_port
                or item["container_port"] == default_port
                or (
                    expected_target is not None
                    and item["container_port"] == expected_target
                )
            ),
            None,
        )
        if match is None:
            continue
        answers[variable] = _replace_endpoint(
            default, _published_host(), int(match["host_port"])
        )
    for endpoint in endpoints:
        kind = str(endpoint["kind"]).upper().replace("-", "_")
        candidates = set(endpoint["configuration_names"]) | {
            f"{kind}_HOST",
            f"{kind}_PORT",
        }
        for variable in sorted(names & candidates):
            if variable in answers:
                continue
            if variable.endswith("_HOST"):
                value = _published_host()
            elif variable.endswith("_PORT"):
                value = str(endpoint["host_port"])
            elif variable.endswith("BOOTSTRAP_SERVERS"):
                value = f"{_published_host()}:{endpoint['host_port']}"
            else:
                value = str(endpoint["external_address"])
            answers[variable] = value
    return answers


def _internal_overrides(
    environment: ProvisionedEnvironment, config: dict[str, Any]
) -> dict[str, str]:
    """The same inferred endpoints, addressed from another Compose container."""
    endpoints = environment.service_endpoints or _service_endpoints(environment, config)
    declared = _declared_port_targets(Path(environment.compose_file))
    answers: dict[str, str] = {}
    for variable, default in _url_settings(Path(environment.source)):
        parsed = urlsplit(default)
        try:
            default_port = parsed.port or (443 if parsed.scheme == "https" else 80)
        except ValueError:
            continue
        expected_target = declared.get(default_port)
        match = next(
            (
                item
                for item in endpoints
                if item["host_port"] == default_port
                or item["configured_host_port"] == default_port
                or item["container_port"] == default_port
                or (
                    expected_target is not None
                    and item["container_port"] == expected_target
                )
            ),
            None,
        )
        if match is not None:
            answers[variable] = _replace_endpoint(
                default, str(match["service"]), int(match["container_port"])
            )
    external = _overrides(environment, config)
    by_name: dict[str, dict[str, Any]] = {}
    for endpoint in endpoints:
        for name in endpoint["configuration_names"]:
            by_name[name] = endpoint
        kind = str(endpoint["kind"]).upper().replace("-", "_")
        by_name[f"{kind}_HOST"] = endpoint
        by_name[f"{kind}_PORT"] = endpoint
    for variable in external:
        if variable in answers or variable not in by_name:
            continue
        endpoint = by_name[variable]
        if variable.endswith("_HOST"):
            value = str(endpoint["service"])
        elif variable.endswith("_PORT"):
            value = str(endpoint["container_port"])
        elif variable.endswith("BOOTSTRAP_SERVERS"):
            value = f"{endpoint['service']}:{endpoint['container_port']}"
        else:
            value = str(endpoint["internal_address"])
        answers[variable] = value
    if environment.managed and len(environment.runtime_services) == 1:
        # The harness-generated Compose adapter owns these values.  Its runtime service carries
        # the complete connector assembled by ``_managed_service`` (database, user and any
        # run-local credentials), while endpoint inference above can only reconstruct a generic
        # host/port URL.  Prefer the generated connector so starting the submitted runtime cannot
        # accidentally turn e.g. ``mysql://harness:.../voice`` into ``mysql://mysql:3306``.
        runtime = config.get("services", {}).get(environment.runtime_services[0]) or {}
        generated = _environment_values(runtime)
        endpoint_names = {
            str(name)
            for endpoint in endpoints
            for name in endpoint.get("configuration_names", [])
        }
        for name in endpoint_names:
            value = generated.get(name, "").strip()
            if value:
                answers[name] = value
    return answers


def _environment_values(service: dict[str, Any]) -> dict[str, str]:
    raw = service.get("environment") or {}
    if isinstance(raw, list):
        return dict(
            entry.split("=", 1) if "=" in entry else (entry, "") for entry in raw
        )
    return {str(key): str(value) for key, value in raw.items()}


def postgres_dsn(destination: str | Path) -> str:
    """Resolve the submitted Compose project's Postgres endpoint without persisting its secret."""
    environment = ProvisionedEnvironment.load(Path(destination))
    if environment is None or not environment.running:
        raise ProvisionError(f"no running environment recorded at {destination}")
    config = _config(environment)
    candidates: list[tuple[str, dict[str, Any]]] = []
    for name in environment.services:
        service = config["services"].get(name) or {}
        image = str(service.get("image") or "").lower()
        targets = {int(port.get("target") or 0) for port in service.get("ports") or []}
        if image.startswith("postgres:") or 5432 in targets:
            candidates.append((name, service))
    if len(candidates) != 1:
        raise ProvisionError(
            "expected exactly one Postgres service in the submitted environment, found "
            + (", ".join(name for name, _ in candidates) or "none")
        )
    name, service = candidates[0]
    values = _environment_values(service)
    user = values.get("POSTGRES_USER") or "postgres"
    password = values.get("POSTGRES_PASSWORD") or ""
    database = values.get("POSTGRES_DB") or user
    port = _published_port(environment, name, 5432)
    return (
        f"postgresql://{quote(user, safe='')}:{quote(password, safe='')}"
        f"@{_published_host()}:{port}/{quote(database, safe='')}"
    )


def _published_host() -> str:
    """Host through which this process reaches ports published by Docker.

    A host CLI reaches published ports on loopback. A sandbox talking to a
    remote daemon reaches the same ports through that daemon's gateway.
    Deployment owns the address; provisioning only applies it consistently to
    HTTP services and attached stores.
    """
    return os.environ.get("ALK_DOCKER_PUBLISHED_HOST", "").strip() or "127.0.0.1"


def uses_private_runner_network(environment: ProvisionedEnvironment) -> bool:
    """Whether this process shares the provisioned environment's Compose network."""
    return bool(
        os.environ.get("ALK_RUNNER_CONTAINER", "").strip()
        and environment.runner_network
    )


def reachable_overrides(environment: ProvisionedEnvironment) -> dict[str, str]:
    """Return service addresses reachable from the process executing the harness.

    A local CLI reaches Compose services through published host ports. A hosted worker is
    attached to the run's private Compose network and must use service DNS/container ports;
    Docker Desktop does not guarantee that a container can hairpin through its own published
    ``host.docker.internal`` port.
    """
    if uses_private_runner_network(environment) and environment.internal_overrides:
        return dict(environment.internal_overrides)
    return dict(environment.overrides)


def _runner_service_address(
    environment: ProvisionedEnvironment, address: str, service: str
) -> str:
    """Use a run-unique DNS name when the runner shares many Compose networks.

    A hosted runner is attached to the platform network and to one private network per active
    harness environment. Generic Compose aliases such as ``postgres`` can consequently resolve
    to the platform database instead of this run's database. Submitted containers stay on one
    network and may use service aliases; the multi-network runner must use the unique container
    name Docker registers on the same private network.
    """
    container_id = _run(environment, "ps", "--quiet", service, timeout=30).strip()
    if not container_id:
        raise ProvisionError(f"service {service!r} has no running container")
    container_name = (
        _docker("inspect", "--format", "{{.Name}}", container_id, timeout=30)
        .strip()
        .lstrip("/")
    )
    if not container_name:
        raise ProvisionError(f"service {service!r} has no resolvable container name")
    parsed = urlsplit(address)
    userinfo, separator, _host = parsed.netloc.rpartition("@")
    authority = f"{userinfo}{separator}" if separator else ""
    authority += container_name
    if parsed.port is not None:
        authority += f":{parsed.port}"
    return urlunsplit(parsed._replace(netloc=authority))


def attached_postgres_store(destination: str | Path):
    """The standard world-store interface over the repository's running Postgres."""
    from .world.stores.postgres import AttachedPostgresStore, system_first

    environment = ProvisionedEnvironment.load(Path(destination))
    if environment is None or not environment.running:
        raise ProvisionError(f"no running environment recorded at {destination}")
    if uses_private_runner_network(environment):
        candidates = {
            value
            for value in environment.internal_overrides.values()
            if urlsplit(value).scheme in {"postgres", "postgresql"}
        }
        if len(candidates) == 1:
            address = next(iter(candidates))
            services = {
                str(endpoint.get("service") or "")
                for endpoint in environment.service_endpoints
                if str(endpoint.get("kind") or "") == "postgres"
            }
            services.discard("")
            if len(services) == 1:
                address = _runner_service_address(
                    environment, address, next(iter(services))
                )
            # No world role here: the harness's own address, with the system's functions first for the world's SQL.
            return AttachedPostgresStore(system_first(address), admin_dsn=address)
    return AttachedPostgresStore(system_first(postgres_dsn(destination)), admin_dsn=postgres_dsn(destination))


def _configuration_name(value: str) -> str:
    """Extract an environment variable name from a contract's prose or config key."""
    candidates = _configuration_names(value)
    return candidates[0] if candidates else ""


def _configuration_names(value: str) -> list[str]:
    """Extract every env name from fields that may contain comma/slash-separated prose."""
    raw = (value or "").strip()
    candidates = re.findall(r"\b[A-Z][A-Z0-9_]{2,}\b", raw)
    names = [candidate for candidate in candidates if "_" in candidate]
    if not names and re.fullmatch(r"[A-Z][A-Z0-9_]{2,}", raw):
        names = [raw]
    return list(dict.fromkeys(names))


def _contract_runtime_configuration_names(contract: Any | None) -> list[str]:
    names: set[str] = set()
    store = getattr(contract, "data_store", None)
    if store is not None:
        for field_name in ("configured_by", "config_key", "password_from"):
            names.update(
                _configuration_names(str(getattr(store, field_name, "") or ""))
            )
    dependencies = [
        *list(getattr(contract, "dependencies", None) or []),
        *list(getattr(contract, "runtime_dependencies", None) or []),
    ]
    for dependency in dependencies:
        reached = getattr(dependency, "reached", None)
        if reached is None:
            continue
        for field_name in ("dsn_env", "config_key", "user", "password_from"):
            names.update(
                _configuration_names(str(getattr(reached, field_name, "") or ""))
            )
        # LiveKit's worker SDK reads these credentials internally, so a repository may never
        # mention their names in source or Compose. The transport adapter still needs to pass
        # them to the unchanged worker; record only names, never credential values.
        if str(getattr(dependency, "engine", "") or "").lower() == "livekit":
            names.update(("LIVEKIT_URL", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET"))
        if str(getattr(dependency, "engine", "") or "").lower() in {
            "google",
            "gemini",
            "vertex",
            "vertex_ai",
        }:
            names.update(
                (
                    "GOOGLE_APPLICATION_CREDENTIALS",
                    "GOOGLE_CLOUD_PROJECT",
                    "GOOGLE_CLOUD_LOCATION",
                )
            )
    supplied = os.environ.get(RUNTIME_CONFIGURATION_NAMES_ENV, "")
    names.update(
        name
        for name in supplied.split(",")
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name)
    )
    return sorted(name for name in names if not runner_name_reserved(name))


def _saved_runtime_configuration_names(destination: Path) -> list[str]:
    """Recover authorized configuration *names* without reading or persisting their values."""
    names: set[str] = set()
    job_path = destination / "job.json"
    if job_path.is_file():
        try:
            job = json.loads(job_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            job = {}
        agent = job.get("agent") if isinstance(job, dict) else None
        references = agent.get("secret_refs") if isinstance(agent, dict) else None
        if isinstance(references, dict):
            names.update(str(name) for name in references)
        metadata = job.get("metadata") if isinstance(job, dict) else None
        declared = (
            metadata.get("environment_value_names")
            if isinstance(metadata, dict)
            else None
        )
        if isinstance(declared, list):
            names.update(str(name) for name in declared)

    previous = ProvisionedEnvironment.load(destination)
    if previous is not None:
        names.update(previous.runtime_configuration_names)

    return sorted(
        name
        for name in names
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name)
        and not runner_name_reserved(name)
    )


def _managed_service(
    engine: str,
    *,
    version: str,
    database: str,
    user: str,
    init_mounts: list[str],
) -> tuple[dict[str, Any], str, str]:
    """A real infrastructure service, its internal connector and default config name."""
    if engine == "clickhouse":
        return (
            {
                "image": f"clickhouse/clickhouse-server:{version or '24.8'}",
                "environment": {
                    "CLICKHOUSE_DB": database,
                    "CLICKHOUSE_USER": user,
                    "CLICKHOUSE_PASSWORD": "",
                    "CLICKHOUSE_DEFAULT_ACCESS_MANAGEMENT": "1",
                },
                "ports": [
                    "${HARNESS_CLICKHOUSE_HTTP_PORT:-58123}:8123",
                    "${HARNESS_CLICKHOUSE_NATIVE_PORT:-59000}:9000",
                ],
                "healthcheck": {
                    "test": [
                        "CMD",
                        "wget",
                        "--spider",
                        "-q",
                        "http://127.0.0.1:8123/ping",
                    ],
                    "interval": "1s",
                    "timeout": "3s",
                    "retries": 60,
                },
                "volumes": init_mounts,
            },
            f"http://{quote(user, safe='')}@clickhouse:8123/{quote(database, safe='')}",
            "CLICKHOUSE_URL",
        )
    if engine == "postgres":
        return (
            {
                "image": f"postgres:{version or '16'}",
                "environment": {
                    "POSTGRES_DB": database,
                    "POSTGRES_USER": user,
                    "POSTGRES_HOST_AUTH_METHOD": "trust",
                },
                "ports": ["${HARNESS_POSTGRES_PORT:-55432}:5432"],
                "healthcheck": {
                    "test": ["CMD-SHELL", f"pg_isready -U {user} -d {database}"],
                    "interval": "1s",
                    "timeout": "3s",
                    "retries": 30,
                },
                "volumes": init_mounts,
            },
            f"postgresql://{user}@postgres:5432/{database}",
            "DATABASE_URL",
        )
    if engine == "mysql":
        return (
            {
                "image": f"mysql:{version or '8.4'}",
                "environment": {
                    "MYSQL_DATABASE": database,
                    "MYSQL_USER": user,
                    "MYSQL_PASSWORD": "harness-local",
                    "MYSQL_ROOT_PASSWORD": "harness-root-local",
                },
                "ports": ["${HARNESS_MYSQL_PORT:-53306}:3306"],
                "healthcheck": {
                    "test": [
                        "CMD-SHELL",
                        "mysqladmin ping -h 127.0.0.1 -u$$MYSQL_USER "
                        "-p$$MYSQL_PASSWORD --silent",
                    ],
                    "interval": "1s",
                    "timeout": "5s",
                    "retries": 60,
                },
                "volumes": init_mounts,
            },
            f"mysql://{quote(user, safe='')}:harness-local@mysql:3306/"
            f"{quote(database, safe='')}",
            "DATABASE_URL",
        )
    if engine == "redis":
        return (
            {
                "image": f"redis:{version or '7-alpine'}",
                "ports": ["${HARNESS_REDIS_PORT:-56379}:6379"],
                "healthcheck": {
                    "test": ["CMD", "redis-cli", "ping"],
                    "interval": "1s",
                    "timeout": "3s",
                    "retries": 30,
                },
            },
            "redis://redis:6379",
            "REDIS_URL",
        )
    if engine == "mongodb":
        return (
            {
                "image": f"mongo:{version or '7'}",
                "ports": ["${HARNESS_MONGODB_PORT:-57017}:27017"],
                "healthcheck": {
                    "test": [
                        "CMD",
                        "mongosh",
                        "--quiet",
                        "--eval",
                        "db.adminCommand('ping').ok",
                    ],
                    "interval": "1s",
                    "timeout": "5s",
                    "retries": 60,
                },
            },
            f"mongodb://mongodb:27017/{quote(database, safe='')}",
            "MONGODB_URL",
        )
    if engine == "qdrant":
        return (
            {
                "image": f"qdrant/qdrant:{version or 'v1.13.6'}",
                "ports": ["${HARNESS_QDRANT_HTTP_PORT:-56333}:6333"],
            },
            "http://qdrant:6333",
            "QDRANT_URL",
        )
    if engine == "rabbitmq":
        return (
            {
                # The management plugin is not needed for AMQP workloads and materially raises
                # memory/boot pressure when several isolated jobs start together. Customers can
                # still request a management tag explicitly in their contract.
                "image": f"rabbitmq:{version or '3.13-alpine'}",
                # The image declares /var/lib/rabbitmq as an anonymous volume. On Docker Desktop
                # the initial cookie can be materialized as uid 0 even though the broker runs as
                # uid 100, and the stock entrypoint does not repair that particular file. Seed
                # the run-local cookie with the correct ownership before delegating back to the
                # image entrypoint. ``$$`` is Compose escaping, not host interpolation.
                "entrypoint": [
                    "sh",
                    "-c",
                    'printf %s "$$RABBITMQ_ERLANG_COOKIE" > '
                    "/var/lib/rabbitmq/.erlang.cookie && "
                    "chown rabbitmq:rabbitmq /var/lib/rabbitmq/.erlang.cookie && "
                    "chmod 400 /var/lib/rabbitmq/.erlang.cookie && "
                    'exec docker-entrypoint.sh "$$@"',
                    "--",
                ],
                # Compose does not reliably retain an image's CMD once an exec-form entrypoint is
                # supplied (notably with JSON Compose input on Docker Desktop). Pass the stock
                # broker command explicitly so ``docker-entrypoint.sh`` always receives ``$1``.
                "command": ["rabbitmq-server"],
                "environment": {
                    "RABBITMQ_DEFAULT_USER": "harness",
                    "RABBITMQ_DEFAULT_PASS": "harness-local",
                    # RabbitMQ 3.13 on Docker Desktop can create the image-declared anonymous
                    # data volume's cookie as root before the broker drops to uid 100.  Erlang
                    # then aborts with EACCES.  Supplying an environment-local cookie makes the
                    # broker use the injected value and avoids depending on that image-volume
                    # ownership race. Each Compose project has a private network, so this is an
                    # internal bootstrap credential, never a customer or platform secret.
                    "RABBITMQ_ERLANG_COOKIE": "harness-local-cookie",
                    # Erlang otherwise sizes scheduler/dirty-scheduler pools from the host CPU
                    # count, not the job's practical sandbox share. Concurrent environments can
                    # then exhaust Docker's thread budget during boot even though each broker is
                    # small. Keep the harness-owned broker deterministic and resource-bounded.
                    "RABBITMQ_SERVER_ADDITIONAL_ERL_ARGS": "+S 2:2 +SDcpu 1 +SDio 1",
                },
                "ports": ["${HARNESS_RABBITMQ_PORT:-55672}:5672"],
                "healthcheck": {
                    "test": ["CMD", "rabbitmq-diagnostics", "-q", "ping"],
                    "interval": "1s",
                    "timeout": "5s",
                    "retries": 90,
                },
            },
            "amqp://harness:harness-local@rabbitmq:5672/%2F",
            "AMQP_URL",
        )
    if engine == "nats":
        return (
            {
                "image": f"nats:{version or '2.10-alpine'}",
                "command": ["-js", "-m", "8222"],
                "ports": [
                    "${HARNESS_NATS_PORT:-54222}:4222",
                    "${HARNESS_NATS_MONITORING_PORT:-58222}:8222",
                ],
                "healthcheck": {
                    "test": [
                        "CMD",
                        "wget",
                        "--spider",
                        "-q",
                        "http://127.0.0.1:8222/healthz",
                    ],
                    "interval": "1s",
                    "timeout": "5s",
                    "retries": 60,
                },
            },
            "nats://nats:4222",
            "NATS_URL",
        )
    if engine == "minio":
        return (
            {
                "image": f"minio/minio:{version or 'RELEASE.2025-04-22T22-12-26Z'}",
                "command": ["server", "/data", "--console-address", ":9001"],
                "environment": {
                    "MINIO_ROOT_USER": "harness",
                    "MINIO_ROOT_PASSWORD": "harness-local-secret",
                },
                "ports": [
                    "${HARNESS_MINIO_PORT:-59010}:9000",
                    "${HARNESS_MINIO_CONSOLE_PORT:-59011}:9001",
                ],
                "healthcheck": {
                    "test": [
                        "CMD",
                        "curl",
                        "-f",
                        "http://127.0.0.1:9000/minio/health/ready",
                    ],
                    "interval": "1s",
                    "timeout": "5s",
                    "retries": 60,
                },
            },
            "http://minio:9000",
            "S3_ENDPOINT_URL",
        )
    raise ProvisionError(f"managed_dependency_unsupported: {engine}")


def _managed_compose(
    source: Path,
    destination: Path,
    contract: Any,
    generated_runtime: GeneratedRuntimePlan | None = None,
) -> Path | None:
    """Write a harness-owned adapter for a supported source-declared data store.

    This is deliberately registry-like and explicit.  A recognized engine gets its real service;
    an unknown engine returns no adapter and provisioning fails clearly rather than substituting
    Postgres or an in-memory fake with different behavior.
    """
    store = getattr(contract, "data_store", None)
    kind = str(getattr(store, "kind", "") or "").lower()
    dependencies = list(getattr(contract, "dependencies", None) or [])
    supported = (
        "clickhouse",
        "postgres",
        "mysql",
        "redis",
        "mongodb",
        "qdrant",
        "rabbitmq",
        "nats",
        "minio",
    )
    primary_engine = next((one for one in supported if one in kind), "")
    requested: list[tuple[str, Any | None]] = []
    embedded_store = any(
        marker in kind.replace("-", "_").replace(" ", "_")
        for marker in (
            "in_process",
            "in_memory",
            "memory",
            "sqlite",
            "filesystem",
            "file_store",
            "local_state",
        )
    )
    unsupported_declared = bool(kind) and not primary_engine and not embedded_store
    dependency_manifest = ""
    if generated_runtime is not None:
        manifest = (
            source / generated_runtime.component / generated_runtime.dependency_file
        )
        if manifest.is_file():
            dependency_manifest = (
                manifest.read_text(encoding="utf-8", errors="replace")
                .lower()
                .replace("_", "-")
            )
    if primary_engine:
        requested.append((primary_engine, None))
    for dependency in dependencies:
        description = (
            f"{getattr(dependency, 'name', '')} {getattr(dependency, 'engine', '')} "
            f"{getattr(dependency, 'kind', '')} {getattr(dependency, 'what', '')}"
        ).lower()
        engine = next((one for one in supported if one in description), "")
        declared_engine = str(getattr(dependency, "engine", "") or "").strip()
        reached = getattr(dependency, "reached", None)
        dsn_env = str(getattr(reached, "dsn_env", "") or "").strip()
        config_key = str(getattr(reached, "config_key", "") or "").strip()
        password_from = str(getattr(reached, "password_from", "") or "").strip()
        normalized_description = description.replace("-", "_").replace(" ", "_")
        reached_host = str(getattr(reached, "host", "") or "").strip()
        normalized_reached_host = reached_host.replace("-", "_").replace(" ", "_")
        embedded_engine = any(
            marker in normalized_description
            for marker in ("sqlite", "in_process", "in_memory", "filesystem")
        )
        embedded_dependency = bool(
            reached
            and (
                str(getattr(reached, "loader_module", "") or "").strip()
                or str(getattr(reached, "loader_function", "") or "").strip()
            )
            and not dsn_env
            and not str(getattr(reached, "config_key", "") or "").strip()
            and not str(getattr(reached, "password_from", "") or "").strip()
            # SQLite is process-local even when source understanding describes the host in
            # prose (for example ``in-memory :memory:``) instead of using the literal sentinel.
            # It is embedded state, not an external service ALK must supply.
            and (embedded_engine or reached_host in {"", ":memory:"})
            and not getattr(reached, "port", None)
            and not str(getattr(reached, "database", "") or "").strip()
        )
        package_name = re.split(r"[<>=!~\s\[]", declared_engine, maxsplit=1)[0]
        packaged_dependency = bool(
            generated_runtime is not None
            and package_name
            and package_name.lower().replace("_", "-") in dependency_manifest
            and not dsn_env
            and not config_key
            and not password_from
            and not str(getattr(reached, "database", "") or "").strip()
            and not (reached_host not in {"", ":memory:"})
            and not getattr(reached, "port", None)
        )
        external_provider = bool(
            reached
            and (password_from or dsn_env or config_key)
            and not str(getattr(reached, "database", "") or "").strip()
        )
        # Hosted model, speech and media providers are reached with customer credentials; they
        # are not infrastructure ALK can or should synthesize. Source understanding occasionally
        # records the provider accurately but omits its well-known credential variable. Keep that
        # contract omission in preflight/credential UX instead of misclassifying Gemini or
        # Deepgram as an unsupported Docker service.
        hosted_provider = any(
            marker in normalized_description
            for marker in (
                "openai",
                "anthropic",
                "gemini",
                "vertex_ai",
                "deepgram",
                "cartesia",
                "elevenlabs",
                "livekit",
                "retell",
                "vapi",
                "daily",
            )
        )
        # A submitted image can own process-local runtime dependencies such as an ONNX VAD
        # model downloaded by its Dockerfile. They are not infrastructure ALK must synthesize.
        # Keep this deliberately structural and narrow: an unknown customer service with no
        # explicit local-runtime reachability remains unsupported, and any network/database or
        # credential seam prevents this classification.
        local_runtime_dependency = bool(
            reached
            and any(
                marker in normalized_reached_host
                for marker in (
                    "in_process",
                    "in_memory",
                    "local_model",
                    "model_file",
                    "downloaded_at_build",
                    "on_device",
                    "embedded_runtime",
                )
            )
            and not dsn_env
            and not config_key
            and not password_from
            and not getattr(reached, "port", None)
            and not str(getattr(reached, "database", "") or "").strip()
        )
        if (
            not engine
            and declared_engine
            and not external_provider
            and not hosted_provider
            and not embedded_dependency
            and not packaged_dependency
            and not local_runtime_dependency
        ):
            unsupported_declared = True
        if engine and engine not in {name for name, _ in requested}:
            requested.append((engine, dependency))
    # A standalone Dockerfile needs no service adapter. A Dockerfile whose contract names a
    # service we cannot supply is different: do not silently omit that dependency and pretend
    # the environment is complete.
    if unsupported_declared:
        return None
    runtime = getattr(contract, "runtime", None)
    dockerfile_value = str(getattr(runtime, "dockerfile", "") or "Dockerfile")
    dockerfile = source / dockerfile_value
    if generated_runtime is None and not dockerfile.is_file():
        if not requested:
            return None
        raise ProvisionError(
            "the agent requires "
            + ", ".join(engine for engine, _ in requested)
            + " but ships neither Compose nor a Dockerfile; "
            "the harness can provision dependencies only when it can run the submitted code"
        )

    init_mounts: list[str] = []
    try:
        schema_entries = parse_schema_from_entries(getattr(store, "schema_from", ""))
    except ValueError:
        schema_entries = []
    source_root = source.resolve()
    mount_index = 1
    for schema_value in schema_entries:
        # ``schema_from`` is evidence extracted from source, not guaranteed to be a path. Models
        # may accurately describe an inline DDL constant here (including table names), and feeding
        # that prose to ``stat`` can raise ENAMETOOLONG before a submitted Dockerfile is built.
        # Only a real path contained by the submitted checkout is eligible for an init mount.
        try:
            schema = (source / schema_value).resolve()
            schema_is_source_path = (
                schema.is_relative_to(source_root) and schema.exists()
            )
        except (OSError, RuntimeError, ValueError):
            schema_is_source_path = False
        if schema_is_source_path and (
            schema.is_dir() or schema.suffix.lower() == ".sql"
        ):
            if schema.is_dir():
                target = (
                    "/docker-entrypoint-initdb.d/source"
                    if mount_index == 1 and len(schema_entries) == 1
                    else f"/docker-entrypoint-initdb.d/{mount_index:03d}-source"
                )
            else:
                target = f"/docker-entrypoint-initdb.d/{mount_index:03d}-source.sql"
            init_mounts.append(f"{schema}:{target}:ro")
            mount_index += 1

    database = str(getattr(store, "database", "") or "harness")
    user = str(getattr(store, "user", "") or "harness")
    services: dict[str, Any] = {}
    runtime_environment: dict[str, str] = {}
    depends_on: dict[str, Any] = {}
    for engine, declared_dependency in requested:
        version = str(
            getattr(declared_dependency, "version", "")
            or (getattr(store, "version", "") if engine == primary_engine else "")
            or ""
        )
        service, internal_dsn, default_variable = _managed_service(
            engine,
            version=version,
            database=database,
            user=user,
            init_mounts=init_mounts if engine == primary_engine else [],
        )
        variable = ""
        if engine == primary_engine:
            variable = _configuration_name(
                str(getattr(store, "config_key", "") or "")
                or str(getattr(store, "configured_by", "") or "")
            )
        if declared_dependency is not None:
            reached = getattr(declared_dependency, "reached", None)
            variable = variable or _configuration_name(
                str(getattr(reached, "dsn_env", "") or "")
                or str(getattr(reached, "config_key", "") or "")
            )
        runtime_environment[variable or default_variable] = internal_dsn
        if engine == "minio":
            # These are harness-owned, run-local credentials for the isolated MinIO service,
            # not customer credentials. They never enter HarnessJob or SecretRef payloads.
            runtime_environment.update(
                {
                    "AWS_ACCESS_KEY_ID": "harness",
                    "AWS_SECRET_ACCESS_KEY": "harness-local-secret",
                    "AWS_DEFAULT_REGION": "us-east-1",
                }
            )
        services[engine] = service
        depends_on[engine] = {"condition": "service_healthy"}
    platform_value = str(getattr(runtime, "platform", "") or "")
    if not platform_value:
        declared_platforms: set[str] = set()
        for name in COMPOSE_FILES:
            compose = source / name
            if not compose.is_file():
                continue
            declared_platforms.update(
                match.group(1)
                for match in re.finditer(
                    r"(?m)^\s*platform\s*:\s*['\"]?([^'\"\s#]+)",
                    compose.read_text(encoding="utf-8", errors="replace"),
                )
            )
        if len(declared_platforms) == 1:
            platform_value = declared_platforms.pop()
    build_context = str(source)
    if generated_runtime is not None:
        build_context = generated_runtime.context_directory
        dockerfile_value = GENERATED_DOCKERFILE
    runtime_service: dict[str, Any] = {
        "build": {"context": build_context, "dockerfile": dockerfile_value},
        "profiles": ["harness-runtime"],
        "environment": runtime_environment,
        "depends_on": depends_on,
    }
    if generated_runtime is not None:
        runtime_service["command"] = list(generated_runtime.command)
    if platform_value:
        runtime_service["platform"] = platform_value
    services["agent-runtime"] = runtime_service
    document = {"services": services}
    destination.mkdir(parents=True, exist_ok=True)
    target = destination / "managed-compose.json"
    target.write_text(json.dumps(document, indent=2), encoding="utf-8")
    return target


def provision(
    source: str | Path,
    destination: str | Path,
    contract: Any | None = None,
) -> ProvisionedEnvironment:
    """Start and record the environment described by one source repository."""
    source_root = Path(source).expanduser().resolve()
    destination = Path(destination).expanduser().resolve()
    if destination == source_root:
        raise ProvisionError("provision_destination_is_source")
    runtime = getattr(contract, "runtime", None)
    if (
        getattr(runtime, "execution", "auto") != "auto"
        or getattr(runtime, "service", "")
        or getattr(runtime, "required_environment", {})
    ):
        raise ProvisionError(
            "runtime_selection_unsupported: explicit selection and process admission require the certified process lane"
        )
    packaging = inspect_packaging(source_root)
    generated_runtime: GeneratedRuntimePlan | None = None
    explicit_compose = str(
        getattr(getattr(contract, "runtime", None), "compose_file", "") or ""
    )
    explicit_dockerfile = str(
        getattr(getattr(contract, "runtime", None), "dockerfile", "") or ""
    )
    # A Compose service commonly builds from the repository's Dockerfile. When understanding
    # records both, Compose remains the authoritative full-stack runtime; the Dockerfile is not a
    # competing selection. Ambiguous repositories are rejected earlier by packaging admission.
    if explicit_compose:
        selected_compose = (source_root / explicit_compose).resolve()
        try:
            selected_compose.relative_to(source_root)
        except ValueError as exc:
            raise ProvisionError(
                "runtime Compose file escapes the submitted repository"
            ) from exc
        if not selected_compose.is_file():
            raise ProvisionError(
                f"runtime Compose file does not exist: {explicit_compose}"
            )
        explicit_candidate = next(
            (
                item
                for item in packaging.candidates
                if item.kind is PackagingKind.COMPOSE
                and item.path == Path(explicit_compose).as_posix()
            ),
            None,
        )
        if explicit_candidate is None:
            raise ProvisionError(
                "runtime Compose file is not a supported submitted Compose file: "
                f"{explicit_compose}"
            )
        blocking = [
            finding.message
            for finding in explicit_candidate.findings
            if finding.blocking
            and not (
                finding.code == "compose_env_file_missing"
                # The explicit runtime came from the saved contract.  ALK renders a private
                # override below that removes the missing env_file, while start_runtime injects
                # the resolved job-scoped values.  Requiring a worker-only process variable here
                # made the same bundle resumable from hosted execution but not from the CLI.
                and contract is not None
            )
        ]
        if blocking:
            raise ProvisionError("packaging preflight failed: " + "; ".join(blocking))
        compose = selected_compose
    elif explicit_dockerfile:
        selected_dockerfile = (source_root / explicit_dockerfile).resolve()
        try:
            selected_dockerfile.relative_to(source_root)
        except ValueError as exc:
            raise ProvisionError(
                "runtime Dockerfile escapes the submitted repository"
            ) from exc
        if not selected_dockerfile.is_file():
            raise ProvisionError(
                f"runtime Dockerfile does not exist: {explicit_dockerfile}"
            )
        explicit_candidate = next(
            (
                item
                for item in packaging.candidates
                if item.kind is PackagingKind.DOCKERFILE
                and item.path == Path(explicit_dockerfile).as_posix()
            ),
            None,
        )
        blocking = [
            finding.message
            for finding in (explicit_candidate.findings if explicit_candidate else [])
            if finding.blocking
        ]
        if blocking:
            raise ProvisionError("packaging preflight failed: " + "; ".join(blocking))
        compose = None
    elif packaging.ready and packaging.selected_kind is PackagingKind.COMPOSE:
        assert packaging.selected_path is not None
        compose = source_root / packaging.selected_path
    elif packaging.ready and packaging.selected_kind is PackagingKind.DOCKERFILE:
        compose = None
    elif packaging.candidates:
        details = list(packaging.notes)
        details.extend(
            finding.message
            for candidate in packaging.candidates
            for finding in candidate.findings
            if finding.blocking
        )
        raise ProvisionError("packaging preflight failed: " + "; ".join(details))
    else:
        compose = None
    managed = False
    if compose is None and contract is not None:
        if not packaging.candidates and not (source_root / "Dockerfile").is_file():
            try:
                from .input_requests import active_input_policy

                generated_runtime = prepare_generated_runtime(
                    source_root,
                    destination,
                    getattr(contract, "runtime", None),
                    input_policy=active_input_policy(),
                )
            except GeneratedRuntimeError as exc:
                dependencies = list(getattr(contract, "dependencies", None) or [])
                required = [
                    str(getattr(item, "engine", "") or getattr(item, "name", ""))
                    for item in dependencies
                ]
                prefix = (
                    "the agent requires "
                    + ", ".join(item for item in required if item)
                    + " but ships neither Compose nor a Dockerfile; "
                    if required
                    else ""
                )
                raise ProvisionError(prefix + str(exc)) from exc
        compose = _managed_compose(
            source_root, destination, contract, generated_runtime=generated_runtime
        )
        managed = compose is not None
    if compose is None:
        raise ProvisionError(
            f"{source_root} does not ship a Compose file; a non-Compose runtime adapter is required"
        )
    fingerprint = local_build_fingerprint(source_root, exclude=destination)
    runtime_fingerprint = generated_runtime.fingerprint if generated_runtime else ""
    runtime_configuration_names = sorted(
        {
            *_contract_runtime_configuration_names(contract),
            *_saved_runtime_configuration_names(destination),
        }
    )
    existing = ProvisionedEnvironment.load(destination)
    if (
        existing
        and Path(existing.source) == source_root
        and existing.source_fingerprint == fingerprint
        and existing.runtime_fingerprint == runtime_fingerprint
        and existing.running
    ):
        # Verify rather than trusting a stale file left by a killed process.
        if not existing.services or _run(
            existing, "ps", "--status", "running", "--quiet", check=False, timeout=30
        ):
            config = _config(existing)
            _validate_compose_security(config, source=_source_roots(existing))
            existing.runtime_services = _runtime_services(config, contract)
            existing.services = _started_services(config, existing.runtime_services)
            existing.service_endpoints = _service_endpoints(existing, config)
            _wait_for_environment_endpoints(existing)
            existing.overrides = _overrides(existing, config)
            existing.internal_overrides = _internal_overrides(existing, config)
            existing.runtime_configuration_names = runtime_configuration_names
            existing.skipped_setting_names = skipped_setting_names(existing)
            existing.save(destination)
            return existing

    # A recorded project belongs only to this session. If its source changed or its process died,
    # remove its test volumes before replacing it so stale rows and orphan containers cannot be
    # mistaken for the newly submitted environment.
    if existing is not None and existing.running:
        _detach_runner_network(existing)
        _run(
            existing,
            "down",
            "--volumes",
            "--remove-orphans",
            check=False,
            timeout=120,
        )

    project = "fagi-harness-" + secrets.token_hex(4)
    environment = ProvisionedEnvironment(
        source=str(source_root),
        compose_file=str(compose),
        project=project,
        port_variables=port_variables(compose),
        source_fingerprint=fingerprint,
        managed=managed,
        generated_runtime_plan=(
            str(destination / "generated-runtime.json") if generated_runtime else ""
        ),
        runtime_fingerprint=runtime_fingerprint,
        runtime_configuration_names=runtime_configuration_names,
    )
    environment.skipped_setting_names = skipped_setting_names(environment)
    _write_initial_env_file_override(destination, environment)
    # Record the project before the first Compose call, not running: a worker killed mid-boot
    # then leaves an environment that ``stop`` can find, so it removes the job file and tears the
    # half-built stack down. The reuse and replace checks only act on a running environment.
    environment.save(destination)
    config = _config(environment)
    _validate_compose_security(config, source=_source_roots(environment))
    _write_port_override(destination, environment, config)
    if environment.compose_override_file:
        config = _config(environment)
        _validate_compose_security(config, source=_source_roots(environment))
    environment.runtime_services = _runtime_services(config, contract)
    environment.services = _started_services(config, environment.runtime_services)
    if not environment.services and len(environment.runtime_services) != 1:
        raise ProvisionError(
            "the Compose file has neither default infrastructure services nor exactly one "
            "opt-in agent runtime"
        )
    try:
        started = time.monotonic()
        # Build the submitted runtime during provisioning so packaging failures surface before a
        # simulation is accepted. A Dockerfile-only agent may legitimately have no infrastructure
        # containers to start; its environment is the isolated, validated, built runtime itself.
        if environment.runtime_services:
            _build_runtime(environment)
        if environment.services:
            _start_managed_services(environment, environment.services)
        environment.service_endpoints = _service_endpoints(environment, config)
        try:
            _wait_for_environment_endpoints(environment)
        except ProvisionError as exc:
            # A submitted stack can be healthy internally while Docker Desktop/the hosted
            # provider has not made its newly published ports reachable from the runner yet.
            # Recreate this run's services and volumes once. This is infrastructure recovery,
            # before any scenario executes; it neither retries nor hides an agent outcome.
            if not environment.services or not str(exc).startswith(
                "environment endpoints did not become ready:"
            ):
                raise
            _detach_runner_network(environment)
            _run(
                environment,
                "down",
                "--volumes",
                "--remove-orphans",
                check=False,
                timeout=120,
            )
            # Reusing the same published port cannot recover a Docker/host forwarding failure.
            # Re-render both interpolated and fixed port mappings before the second boot.
            config = _refresh_compose_ports(destination, environment)
            environment.runtime_services = _runtime_services(config, contract)
            environment.services = _started_services(
                config, environment.runtime_services
            )
            _start_managed_services(environment, environment.services, build=False)
            config = _config(environment)
            environment.runtime_services = _runtime_services(config, contract)
            environment.services = _started_services(
                config, environment.runtime_services
            )
            environment.service_endpoints = _service_endpoints(environment, config)
            _wait_for_environment_endpoints(environment)
        environment.overrides = _overrides(environment, config)
        environment.internal_overrides = _internal_overrides(environment, config)
        environment.running = True
        environment.provision_seconds = round(time.monotonic() - started, 3)
        environment.save(destination)
        return environment
    except Exception:
        _detach_runner_network(environment)
        _run(
            environment,
            "down",
            "--volumes",
            "--remove-orphans",
            check=False,
            timeout=120,
        )
        raise


def provision_if_present(
    source: str | Path, destination: str | Path, contract: Any | None = None
) -> ProvisionedEnvironment | None:
    """Provision a repository's Compose environment, or do nothing for in-process agents."""
    if compose_file(source) is None and contract is None:
        return None
    if compose_file(source) is None:
        store = getattr(contract, "data_store", None)
        dependencies = list(getattr(contract, "dependencies", None) or [])
        runtime = getattr(contract, "runtime", None)
        compose_value = str(getattr(runtime, "compose_file", "") or "")
        dockerfile_value = str(getattr(runtime, "dockerfile", "") or "Dockerfile")
        source_root = Path(source).expanduser().resolve()
        has_runtime = bool(compose_value) or (source_root / dockerfile_value).is_file()
        generated = can_generate_runtime(source, runtime)
        if store is None and not dependencies and not has_runtime and not generated:
            return None
    return provision(source, destination, contract)


def reset(destination: str | Path) -> ProvisionedEnvironment:
    """Return a provisioned environment to the repository's declared seed state.

    This generic reset is deliberately lifecycle-based: removing only this Compose project's
    volumes and recreating its already-built default services works for databases, queues and
    filesystems without guessing their internal reset protocol. Engine-specific snapshot
    adapters may optimise this later, but they must preserve the same observable result.
    """
    destination = Path(destination)
    environment = ProvisionedEnvironment.load(destination)
    if environment is None:
        raise ProvisionError(f"no environment recorded at {destination}")
    if environment.runtime_container:
        stop_runtime(destination)
        environment = ProvisionedEnvironment.load(destination) or environment
    _detach_runner_network(environment)
    _run(
        environment,
        "down",
        "--volumes",
        "--remove-orphans",
        check=False,
        timeout=120,
    )
    started = time.monotonic()
    # After ``down`` no job container is alive, so nothing can change the files between this
    # check and the ``up`` below. Validate before starting anything.
    config = _config(environment)
    _validate_compose_security(config, source=_source_roots(environment))
    if environment.services:
        _start_managed_services(environment, environment.services, build=False)
    recorded_runtime = [
        name for name in environment.runtime_services if name in config["services"]
    ]
    environment.runtime_services = recorded_runtime or _runtime_services(config)
    environment.services = _started_services(config, environment.runtime_services)
    environment.service_endpoints = _service_endpoints(environment, config)
    _wait_for_environment_endpoints(environment)
    environment.overrides = _overrides(environment, config)
    environment.internal_overrides = _internal_overrides(environment, config)
    environment.running = True
    environment.provision_seconds = round(time.monotonic() - started, 3)
    environment.save(destination)
    return environment


def healthy(destination: str | Path) -> bool:
    """Whether the recorded project still has all of its expected services running.

    Runtime providers use this public probe rather than reaching into Compose mechanics.  A
    stale manifest therefore becomes an unhealthy runtime instead of being trusted as ready.
    """
    environment = ProvisionedEnvironment.load(Path(destination))
    if environment is None or not environment.running:
        return False
    if not environment.services:
        if not environment.runtime_services:
            return False
        if not environment.runtime_container:
            return True
        return bool(
            _docker(
                "inspect",
                "--format",
                "{{.State.Running}}",
                environment.runtime_container,
                check=False,
                timeout=30,
            ).strip()
            == "true"
        )
    running = _run(
        environment,
        "ps",
        "--status",
        "running",
        "--services",
        check=False,
        timeout=30,
    )
    found = {line.strip() for line in running.splitlines() if line.strip()}
    if not set(environment.services).issubset(found):
        return False
    try:
        # Provision/reset require a stability window; this is a point-in-time liveness probe.
        _wait_for_environment_endpoints(environment, 1.0, 0.0)
    except ProvisionError:
        return False
    return True


def _docker(*arguments: str, check: bool = True, timeout: int = 120) -> str:
    try:
        completed = subprocess.run(
            ["docker", *arguments],
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        raise ProvisionError(
            f"docker {' '.join(arguments)} could not run: {exc}"
        ) from exc
    output = ((completed.stdout or "") + (completed.stderr or "")).strip()
    if check and completed.returncode:
        raise ProvisionError(
            f"docker {' '.join(arguments)} failed ({completed.returncode}): "
            f"{output or 'no output'}"
        )
    return output


def _remove_unused_harness_networks(*, exclude_project: str = "") -> int:
    """Remove empty networks owned by terminated ALK Compose projects."""
    listing = _docker(
        "network",
        "ls",
        "--filter",
        "label=com.docker.compose.project",
        "--format",
        "{{.Name}}",
        check=False,
        timeout=30,
    )
    removed = 0
    for name in sorted(set(listing.splitlines())):
        if not name.startswith("fagi-harness-") or name == f"{exclude_project}_default":
            continue
        containers = _docker(
            "network",
            "inspect",
            "--format",
            "{{json .Containers}}",
            name,
            check=False,
            timeout=30,
        ).strip()
        try:
            attached = json.loads(containers or "null")
        except json.JSONDecodeError:
            continue
        if attached != {}:
            continue
        result = _docker("network", "rm", name, check=False, timeout=30)
        if "error" not in result.lower():
            removed += 1
    return removed


def _remove_empty_project_default_network(project: str) -> bool:
    """Remove only this run's empty Compose default network after teardown.

    Docker Compose can return successfully from ``down`` while leaving its default
    network behind when the containerized runner was detached immediately before
    teardown. Repeated hosted runs then exhaust Docker's address pools. The network
    name is deterministic and ALK-owned; still require zero attachments before
    removing it, so cleanup can never disconnect another process.
    """
    if not project.startswith("fagi-harness-"):
        return False
    name = f"{project}_default"
    containers = _docker(
        "network",
        "inspect",
        "--format",
        "{{json .Containers}}",
        name,
        check=False,
        timeout=30,
    ).strip()
    try:
        attached = json.loads(containers or "null")
    except json.JSONDecodeError:
        return False
    if attached != {}:
        return False
    result = _docker("network", "rm", name, check=False, timeout=30)
    return "error" not in result.lower()


def _valid_google_credentials(path: Path) -> bool:
    """Google's SDK accepts a path long before it discovers malformed JSON.

    A Compose placeholder such as ``/dev/null`` therefore looks configured during discovery but
    fails only after a paid voice call has started.  Validate the actual host file before mounting
    it into a submitted worker.
    """
    if not path.is_file():
        return False
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return False
    return isinstance(value, dict) and bool(value)


def _runtime_credential_mounts(
    service_environment: dict[str, str], service_config: dict[str, Any]
) -> list[tuple[str, Path, str]]:
    """Resolve credential variables to real host files and their container targets.

    Repository Compose files commonly expose a stable in-container credential path backed by a
    harmless placeholder when run without platform secrets.  The harness replaces that placeholder
    with its platform-owned credential; repository users should not have to copy secrets into the
    submitted source tree.
    """
    declared_volumes = {
        str(volume.get("target", "")): Path(str(volume.get("source", ""))).expanduser()
        for volume in service_config.get("volumes", [])
        if isinstance(volume, dict) and volume.get("target") and volume.get("source")
    }
    mounts: list[tuple[str, Path, str]] = []
    hosted_execution = os.environ.get("ALK_HOSTED_EXECUTION", "").strip() == "1"
    approved_secret_files = {
        name.strip()
        for name in os.environ.get("ALK_RUNTIME_SECRET_FILE_NAMES", "").split(",")
        if name.strip()
    }
    for name, value in service_environment.items():
        if not any(marker in name.upper() for marker in ("CREDENTIAL", "KEY_FILE")):
            continue
        configured = Path(value).expanduser()
        target = f"/run/harness-secrets/{configured.name}"
        source = (
            configured if configured.is_absolute() and configured.is_file() else None
        )
        if hosted_execution and name not in approved_secret_files:
            # A raw path supplied by an untrusted hosted job must never become a host bind mount.
            # Only the provider's opaque secret-file upload flow may authorize file mounts.
            source = None
        if configured.is_absolute() and value in declared_volumes:
            target = value
            declared = declared_volumes[value]
            source = declared if declared.is_file() else None
        if name.upper() == "GOOGLE_APPLICATION_CREDENTIALS":
            if source is None or not _valid_google_credentials(source):
                runtime_value = runtime_configuration_value(name).strip()
                runtime = Path(runtime_value).expanduser() if runtime_value else None
                if (
                    runtime is not None
                    and _valid_google_credentials(runtime)
                    and (not hosted_execution or name in approved_secret_files)
                ):
                    source = runtime
                    # Do not reuse a repository-owned destination when its declared mount is a
                    # placeholder (commonly /dev/null). Compose may retain that service mount
                    # even when ``docker compose run --volume`` supplies a replacement, causing
                    # the worker to see the placeholder. Platform credentials always get an
                    # ALK-owned destination that cannot collide with submitted mounts.
                    target = f"/run/harness-secrets/{runtime.name}"
            if source is None or not _valid_google_credentials(source):
                raise ProvisionError(
                    "the submitted runtime needs GOOGLE_APPLICATION_CREDENTIALS, but no valid "
                    "JSON credential file was mounted for this job; upload the service-account JSON "
                    "through the credential-file control"
                )
        if source is not None:
            mounts.append((name, source.resolve(), target))
    return mounts


def start_runtime(
    destination: str | Path,
    *,
    overrides: dict[str, str] | None = None,
    trace_path: str | Path | None = None,
    publish_ports: list[int] | None = None,
    stable_seconds: float | None = None,
) -> ProvisionedEnvironment:
    """Start the submitted agent/worker service with only test endpoint substitutions."""
    destination = Path(destination)
    environment = ProvisionedEnvironment.load(destination)
    if environment is None or not environment.running:
        raise ProvisionError(f"no running environment recorded at {destination}")
    if len(environment.runtime_services) != 1:
        raise ProvisionError(
            "expected exactly one opt-in agent runtime service, found "
            + (", ".join(environment.runtime_services) or "none")
        )
    service = environment.runtime_services[0]
    container = f"{environment.project}-runtime"
    # The manifest write happens after readiness. A killed harness can therefore leave the
    # session-owned container behind without recording it; always reconcile the deterministic
    # name before starting instead of trusting bookkeeping from a process that may have died.
    _docker("rm", "--force", container, check=False)
    config = _config(environment)
    service_config = config["services"][service]
    service_environment = _environment_values(service_config)
    endpoint_overrides = environment.internal_overrides
    # Endpoints generated for this isolated environment are authoritative. A submitted image may
    # declare a development default such as ``http://harness:8787`` or ``localhost``; retaining
    # it because the variable is present in the service environment disconnects the unchanged
    # agent from the services ALK just provisioned. ``internal_overrides`` already preserves
    # complete managed DSNs (including generated credentials), so it is both safer and more
    # accurate than any submitted default.
    injected = {
        **endpoint_overrides,
        "HARNESS_MODE": "1",
        # The SDK recorder is also a remote LiveKit participant. Agents that
        # wait for an arbitrary participant can otherwise bind their audio
        # input to the silent recorder and stall after one turn. This stable
        # prefix identifies the actual simulated caller across scenarios.
        "HARNESS_CALLER_IDENTITY_PREFIX": "fagi-simulator",
        **(overrides or {}),
    }
    # Values reach Compose for ``--env NAME`` through the job env file (``_compose_values`` adds
    # them), so only a value this call changes is passed again as an override.
    runtime_only: dict[str, str] = {}
    skipped_reserved: set[str] = set()
    for name, value in _runtime_values(environment, skipped_reserved).items():
        rewritten = False
        if name == "LIVEKIT_URL":
            parsed = urlsplit(value)
            if (parsed.hostname or "").lower() in {"127.0.0.1", "localhost", "::1"}:
                port = f":{parsed.port}" if parsed.port else ""
                value = urlunsplit(
                    (
                        parsed.scheme,
                        f"host.docker.internal{port}",
                        parsed.path,
                        parsed.query,
                        parsed.fragment,
                    )
                )
                rewritten = True
        if name not in injected:
            injected[name] = value
            if not rewritten:
                runtime_only[name] = value
    # LiveKit's production worker defaults to INFO, while its framework-owned tool lifecycle
    # events are DEBUG.  Those events are the only generic evidence available when a submitted
    # agent executes tools entirely in-process and does not implement the optional trace seam.
    # This changes logging only, never agent behavior, and raw logs are not retained.
    injected.setdefault(
        "LIVEKIT_LOG_LEVEL",
        os.environ.get("HARNESS_RUNTIME_LOG_LEVEL", "DEBUG").strip() or "DEBUG",
    )
    arguments = [
        "run",
        "--detach",
        "--no-deps",
        "--name",
        container,
    ]
    requested_ports = sorted({int(port) for port in publish_ports or []})
    runner_is_containerized = bool(os.environ.get("ALK_RUNNER_CONTAINER", "").strip())
    for port in requested_ports:
        if port < 1 or port > 65535:
            raise ProvisionError(f"runtime_publish_port_invalid: {port}")
        # Bind only loopback and let Docker allocate the host port. Fixed submitted ports must
        # not collide when two jobs run together. A containerized hosted runner joins the
        # private project network instead and never publishes the ingress on the Docker host.
        if not runner_is_containerized:
            arguments.extend(("--publish", f"127.0.0.1::{port}"))
    trace_volume = ""
    trace_destination = ""
    if trace_path is not None:
        trace = Path(trace_path).expanduser().resolve()
        trace.parent.mkdir(parents=True, exist_ok=True)
        # The submitted runtime commonly runs as a non-root UID that is unrelated to the
        # sandbox runner's UID. Mounting a root-owned result directory and asking that worker to
        # create the trace file makes otherwise-successful tools fail with PermissionError in
        # agents that trace synchronously. Pre-create only the job-owned file and make that file
        # writable across the container boundary; the surrounding artifact tree stays private.
        trace.touch(exist_ok=True)
        trace.chmod(0o666)
        # Mount only this scenario's result folder. Agents that support the generic harness trace
        # seam write semantic/model-facing tool events here; agents that do not simply ignore the
        # variable and the backend proxy remains the fallback evidence source.
        trace_arguments, trace_volume = _runtime_trace_mount(trace)
        arguments.extend(trace_arguments)
        trace_destination = str(trace)
        container_trace = f"/run/harness-trace/{trace.name}"
        # HARNESS_AGENT_TOOL_TRACE is the runtime-level contract. Keep the shorter historical
        # name as a compatibility alias for submitted agents that already adopted it; both point
        # at the same mounted file, so evidence is still collected exactly once.
        injected["HARNESS_AGENT_TOOL_TRACE"] = container_trace
        injected["HARNESS_TOOL_TRACE"] = container_trace
    # Credential paths in a repository env file name host files. Mount them into a stable,
    # read-only container location and replace only the path value; never copy or persist the
    # credential contents in harness artifacts.
    mounted_credentials: set[str] = set()
    for name, source, target in _runtime_credential_mounts(
        service_environment, service_config
    ):
        arguments.extend(("--volume", f"{source}:{target}:ro"))
        injected[name] = target
        mounted_credentials.add(name)
    # Dockerfile/generated runtimes may not declare credential variables in their image or
    # generated Compose model. Provider-authorized file references are still mounted explicitly;
    # discovery controls the env name while the provider controls the source path.
    for name in sorted(
        {
            item.strip()
            for item in os.environ.get("ALK_RUNTIME_SECRET_FILE_NAMES", "").split(",")
            if item.strip()
        }
        - mounted_credentials
    ):
        runtime_path = runtime_configuration_value(name).strip()
        source = Path(runtime_path).expanduser() if runtime_path else None
        valid = source is not None and source.is_file()
        if name == "GOOGLE_APPLICATION_CREDENTIALS":
            valid = bool(source is not None and _valid_google_credentials(source))
        if not valid or source is None:
            raise ProvisionError(f"job-scoped credential file unavailable: {name}")
        target = f"/run/harness-secrets/{name.lower()}"
        arguments.extend(("--volume", f"{source.resolve()}:{target}:ro"))
        injected[name] = target
        mounted_credentials.add(name)
    google_path = injected.get("GOOGLE_APPLICATION_CREDENTIALS", "").strip()
    if google_path and "GOOGLE_APPLICATION_CREDENTIALS" not in mounted_credentials:
        if os.environ.get(
            "ALK_HOSTED_EXECUTION", ""
        ).strip() == "1" and "GOOGLE_APPLICATION_CREDENTIALS" not in {
            name.strip()
            for name in os.environ.get("ALK_RUNTIME_SECRET_FILE_NAMES", "").split(",")
            if name.strip()
        }:
            raise ProvisionError(
                "hosted credential file path rejected; upload "
                "GOOGLE_APPLICATION_CREDENTIALS through the credential-file control"
            )
        google_source = Path(google_path).expanduser()
        if not _valid_google_credentials(google_source):
            raise ProvisionError(
                "GOOGLE_APPLICATION_CREDENTIALS for the generated runtime is not a valid "
                "readable JSON credential file"
            )
        google_target = f"/run/harness-secrets/{google_source.name}"
        arguments.extend(("--volume", f"{google_source.resolve()}:{google_target}:ro"))
        injected["GOOGLE_APPLICATION_CREDENTIALS"] = google_target
    # Compose does not consistently replace a service-declared environment value when ``run -e
    # NAME`` only inherits it from the client process. Pin ALK-owned, non-secret routing values
    # explicitly; credentials and potentially credential-bearing DSNs remain env-only so they
    # never enter argv, logs, or exception text.
    explicit_non_secret = {
        "DEMO_CALLER_ANI",
        "HARNESS_AGENT_TOOL_TRACE",
        "HARNESS_CALLER_IDENTITY_PREFIX",
        "HARNESS_MODE",
        "HARNESS_TOOL_TRACE",
        "LIVEKIT_AGENT_NAME",
        "LIVEKIT_LOG_LEVEL",
        "TOOLS_API_URL",
    }
    # No ``--env`` may name a client-steering name, whatever put it in ``injected``.
    for name in [
        name
        for name in injected
        if client_name_reserved(name) and not tool_credential_name(name)
    ]:
        del injected[name]
        skipped_reserved.add(name)
    _log_skipped_reserved(skipped_reserved - _delivered_agent_settings(environment))
    for name in sorted(injected):
        value = f"{name}={injected[name]}" if name in explicit_non_secret else name
        arguments.extend(("--env", value))
    arguments.append(service)
    process_overrides = {
        name: value
        for name, value in injected.items()
        if runtime_only.get(name) != value
    }
    # ``injected`` is applied only here, so the file validated at provision time was rendered
    # without it. A value such as ``${HARNESS_MODE:+container:x}`` could pass that check and
    # change meaning now; validate the file as ``compose run`` will render it, then run that
    # same rendering instead of letting Compose read the files a second time.
    validated = _config(environment, process_overrides=process_overrides)
    _validate_compose_security(validated, source=_source_roots(environment))
    # The kit's own settings override is added after the check: it only gives the agent's
    # service an ``env_file``, and ``config`` would print the values it holds.
    agent_settings = _agent_settings_override(environment, service)
    try:
        _run(
            environment,
            *arguments,
            timeout=900,
            process_overrides=process_overrides,
            # The env_file paths were for the check only; the job runs the resolved render as it was.
            config_text=json.dumps(
                {key: item for key, item in validated.items() if key != _ENV_FILES_KEY}
            ),
            extra_files=(str(agent_settings),) if agent_settings else (),
        )
    finally:
        if agent_settings is not None:
            _remove_job_directory(agent_settings.parent)
    deadline = time.monotonic() + 60
    # LiveKit workers commonly stay alive while warming VAD/STT/TTS processes and only register
    # for dispatch afterwards.  Starting a room after five seconds races that registration: the
    # container looks healthy, but LiveKit has nobody to dispatch to.  Fifteen seconds covers the
    # observed plugin warm-up while remaining configurable for unusually small or large workers.
    stable_seconds = max(
        0.25,
        float(
            stable_seconds
            if stable_seconds is not None
            else os.environ.get("HARNESS_RUNTIME_STABLE_SECONDS", "15")
        ),
    )
    stable_since: float | None = None
    while time.monotonic() < deadline:
        status = _docker(
            "inspect",
            "--format",
            "{{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{end}}",
            container,
            check=False,
            timeout=10,
        ).strip()
        if status.startswith("running healthy"):
            break
        if status.startswith("running"):
            stable_since = stable_since or time.monotonic()
            # A worker often has no healthcheck. Remaining alive through startup is the strongest
            # generic signal available; an immediate import/configuration crash is still caught.
            # This window must include worker registration, not only process creation.
            if time.monotonic() - stable_since >= stable_seconds:
                break
        else:
            stable_since = None
            if status.startswith(("exited", "dead")):
                logs = _docker(
                    "logs", "--tail", "40", container, check=False, timeout=10
                )
                raise ProvisionError(
                    f"submitted runtime {service!r} exited during startup:\n{logs}"
                )
        time.sleep(0.25)
    else:
        raise ProvisionError(
            f"submitted runtime {service!r} did not become ready within 60s"
        )
    environment.runtime_container = container
    environment.runtime_trace_volume = trace_volume
    environment.runtime_trace_path = trace_destination
    environment.runtime_endpoints = {
        str(port): _runtime_address(container, port) for port in requested_ports
    }
    environment.save(destination)
    return environment


def _runtime_address(container: str, port: int) -> str:
    """Return one submitted-runtime port as an address this runner can reach."""
    if os.environ.get("ALK_RUNNER_CONTAINER", "").strip():
        # The runner joins the project network before using this address. Container names are
        # stable, job-scoped and avoid publishing a customer service on the Docker host.
        return f"{container}:{port}"
    rendered = _docker("port", container, f"{port}/tcp", timeout=30).strip()
    first = next((line.strip() for line in rendered.splitlines() if line.strip()), "")
    if not first:
        raise ProvisionError(f"runtime port {port} was not published by {container}")
    # Docker may render 0.0.0.0 or :: even though the requested binding is loopback. Callers
    # always use local loopback; returning a wildcard host is not a usable endpoint.
    _, separator, host_port = first.rpartition(":")
    if not separator or not host_port.isdigit():
        raise ProvisionError(f"could not parse published runtime address: {first}")
    return f"127.0.0.1:{host_port}"


def runtime_endpoint(
    destination: str | Path, port: int, *, scheme: str = "http"
) -> str:
    """Resolve a declared container port after ``start_runtime`` published it."""
    environment = ProvisionedEnvironment.load(Path(destination))
    if environment is None or not environment.runtime_container:
        raise ProvisionError(f"no running submitted runtime recorded at {destination}")
    address = environment.runtime_endpoints.get(str(port), "")
    if not address:
        raise ProvisionError(f"submitted runtime did not publish container port {port}")
    return f"{scheme}://{address}"


def runtime_logs(destination: str | Path, *, tail: int = 4000) -> str:
    """Read the active submitted runtime's bounded stdout/stderr.

    This is an evidence fallback for frameworks whose tools execute entirely inside the
    customer process and therefore never cross the harness webhook.  The caller must normalize
    framework-specific structured events immediately; raw customer logs are deliberately not
    persisted as artifacts because they can contain credentials or unrelated PII.
    """
    environment = ProvisionedEnvironment.load(Path(destination))
    if environment is None or not environment.runtime_container:
        return ""
    bounded_tail = max(1, min(int(tail), 20_000))
    return _docker(
        "logs",
        "--tail",
        str(bounded_tail),
        environment.runtime_container,
        check=False,
        timeout=30,
    )


def _runtime_trace_mount(trace: Path) -> tuple[list[str], str]:
    """Give a sibling runtime one writable trace target without exposing other jobs.

    Docker resolves bind sources on the daemon host, not inside the runner container. A path
    such as ``/var/lib/alk-sandbox`` can therefore name a Docker volume in the runner while
    accidentally naming an unrelated host directory for ``docker run --volume``. Resolve bind
    mounts to their host source; for named-volume runners, use a one-call exchange volume that is
    copied back on cleanup so a submitted runtime cannot inspect artifacts from another job.
    """
    configured = os.environ.get("ALK_RUNNER_CONTAINER", "").strip()
    if not configured:
        return ["--volume", f"{trace.parent}:/run/harness-trace"], ""
    runner = socket.gethostname() if configured == "self" else configured
    mounts = json.loads(
        _docker(
            "inspect",
            "--format",
            "{{json .Mounts}}",
            runner,
            timeout=30,
        )
        or "[]"
    )
    for mount in mounts:
        destination = Path(str(mount.get("Destination") or ""))
        if not destination.is_absolute():
            continue
        try:
            relative = trace.parent.relative_to(destination)
        except ValueError:
            continue
        kind = str(mount.get("Type") or "")
        if kind == "volume" and mount.get("Name"):
            # ``docker compose run`` does not accept ``--mount`` and ``--volume`` cannot select
            # a subdirectory of another volume. Use a one-call exchange volume instead: the
            # runtime writes there, then stop_runtime copies the one file back into the runner's
            # job volume before deleting the exchange volume.
            exchange = f"alk-trace-{uuid.uuid4().hex[:12]}"
            _docker("volume", "create", exchange, timeout=30)
            _docker(
                "run",
                "--rm",
                "--volume",
                f"{exchange}:/trace",
                "--entrypoint",
                "touch",
                "docker:27-cli",
                f"/trace/{trace.name}",
                timeout=30,
            )
            _docker(
                "run",
                "--rm",
                "--volume",
                f"{exchange}:/trace",
                "--entrypoint",
                "chmod",
                "docker:27-cli",
                "0666",
                f"/trace/{trace.name}",
                timeout=30,
            )
            return ["--volume", f"{exchange}:/run/harness-trace"], exchange
        if kind == "bind" and mount.get("Source"):
            source = Path(str(mount["Source"])) / relative
            return ["--volume", f"{source}:/run/harness-trace"], ""
    # Local Docker execution has no outer runner mount to translate.
    return ["--volume", f"{trace.parent}:/run/harness-trace"], ""


def _attach_runner_network(
    environment: ProvisionedEnvironment, *, alias: str = "alk-harness-runner"
) -> str:
    """Join a containerized runner to an in-memory environment during provisioning."""
    configured = os.environ.get("ALK_RUNNER_CONTAINER", "").strip()
    if not configured:
        return ""
    runner = socket.gethostname() if configured == "self" else configured
    service_container = ""
    if environment.services:
        service_container = _run(
            environment,
            "ps",
            "--quiet",
            environment.services[0],
            timeout=30,
        ).strip()
    elif environment.runtime_container:
        service_container = environment.runtime_container
    else:
        # A runtime-only Compose project creates its network when ``compose run`` starts the
        # worker. Return the stable alias now; the caller invokes this again immediately after
        # startup to make that alias resolvable from the submitted container.
        return alias
    if not service_container:
        raise ProvisionError("could not identify a container in the source environment")
    networks = json.loads(
        _docker(
            "inspect",
            "--format",
            "{{json .NetworkSettings.Networks}}",
            service_container,
            timeout=30,
        )
        or "{}"
    )
    if len(networks) != 1:
        raise ProvisionError(
            "expected the source environment on one private network, found "
            + (", ".join(networks) or "none")
        )
    network = next(iter(networks))
    runner_networks = json.loads(
        _docker(
            "inspect",
            "--format",
            "{{json .NetworkSettings.Networks}}",
            runner,
            timeout=30,
        )
        or "{}"
    )
    if network not in runner_networks:
        _docker("network", "connect", "--alias", alias, network, runner, timeout=30)
    environment.runner_network = network
    return alias


def _detach_runner_network(environment: ProvisionedEnvironment) -> None:
    configured = os.environ.get("ALK_RUNNER_CONTAINER", "").strip()
    if not configured or not environment.runner_network:
        return
    runner = socket.gethostname() if configured == "self" else configured
    _docker(
        "network",
        "disconnect",
        environment.runner_network,
        runner,
        check=False,
        timeout=30,
    )
    environment.runner_network = ""


def connect_runner_network(
    destination: str | Path, *, alias: str = "alk-harness-runner"
) -> str:
    """Join this runner to the submitted environment's private network.

    A per-call webhook lives in the runner process. The submitted agent runs in
    the repository's Compose network, so a hosted/containerized runner must
    join that network explicitly; host loopback and host-published ports are
    neither private nor reliably reachable from sibling containers.
    """
    destination = Path(destination)
    environment = ProvisionedEnvironment.load(destination)
    if environment is None or not environment.running:
        raise ProvisionError(f"no running environment recorded at {destination}")
    connected = _attach_runner_network(environment, alias=alias)
    environment.save(destination)
    return connected


def runtime_environment(destination: str | Path) -> dict[str, str]:
    """Return the submitted worker's rendered environment without writing it to artifacts."""
    environment = ProvisionedEnvironment.load(Path(destination))
    if environment is None or not environment.running:
        raise ProvisionError(f"no running environment recorded at {destination}")
    if len(environment.runtime_services) != 1:
        raise ProvisionError(
            "expected exactly one opt-in agent runtime service, found "
            + (", ".join(environment.runtime_services) or "none")
        )
    config = _config(environment)
    values = _environment_values(config["services"][environment.runtime_services[0]])
    for name in environment.runtime_configuration_names:
        value = runtime_configuration_value(name).strip()
        if value:
            values[name] = value
    return values


def infer_livekit_agent_name(destination: str | Path) -> str:
    """Read the worker's configured or source-default LiveKit dispatch name."""
    configured = runtime_environment(destination).get("LIVEKIT_AGENT_NAME", "").strip()
    if configured:
        return configured
    environment = ProvisionedEnvironment.load(Path(destination))
    if environment is None:
        return ""
    return infer_livekit_agent_name_from_source(
        Path(environment.source), ignored_parts=_FINGERPRINT_IGNORED
    )


def activate_voice_environment(
    destination: str | Path, *, system_prompt: str = ""
) -> dict[str, str]:
    """Make source-owned voice credentials available to the in-process simulator.

    Compose has already resolved the repository's env files. Values are copied only into this
    process for the duration of the harness process and are never added to environment.json or
    run artifacts. Existing platform-wide simulator settings always win.
    """
    values = runtime_environment(destination)
    # Only connection names the controller itself reads, and never a name the controller
    # reserves: a job's GOOGLE_CLOUD_LOCATION must not join the host's Vertex credentials.
    allowed = {
        "LIVEKIT_URL",
        "LIVEKIT_API_KEY",
        "LIVEKIT_API_SECRET",
        "DEEPGRAM_API_KEY",
        "GEMINI_API_KEY",
        "OPENAI_API_KEY",
        "ELEVEN_API_KEY",
        "ELEVENLABS_API_KEY",
    }
    # Nor a value the caller sent as a target_provider ref: the compose config is rendered with
    # those under their own names, so only the name tells them from the repository's own.
    target_aliases = target_provider_aliases()
    allowed = {
        name
        for name in allowed
        if name in CONTROLLER_CONNECTION_NAMES
        and not controller_name_reserved(name)
        and name not in target_aliases
    }
    activated: dict[str, str] = {}
    for name in allowed:
        value = values.get(name, "").strip()
        if value and not os.environ.get(name, "").strip():
            os.environ[name] = value
            activated[name] = value
    agent_name = infer_livekit_agent_name(destination)
    if agent_name and not os.environ.get("LIVEKIT_TARGET_AGENT_NAME", "").strip():
        os.environ["LIVEKIT_TARGET_AGENT_NAME"] = agent_name
        activated["LIVEKIT_TARGET_AGENT_NAME"] = agent_name
    if system_prompt and not os.environ.get("LIVEKIT_TARGET_SYSTEM_PROMPT", "").strip():
        os.environ["LIVEKIT_TARGET_SYSTEM_PROMPT"] = system_prompt
        activated["LIVEKIT_TARGET_SYSTEM_PROMPT"] = system_prompt
    return activated


def stop_runtime(destination: str | Path) -> bool:
    """Stop only the submitted worker, leaving its scenario infrastructure running."""
    destination = Path(destination)
    environment = ProvisionedEnvironment.load(destination)
    if environment is None or not environment.runtime_container:
        return False
    if environment.runtime_trace_volume and environment.runtime_trace_path:
        trace = Path(environment.runtime_trace_path)
        trace.parent.mkdir(parents=True, exist_ok=True)
        _docker(
            "cp",
            f"{environment.runtime_container}:/run/harness-trace/{trace.name}",
            str(trace),
            check=False,
        )
    _docker("rm", "--force", environment.runtime_container, check=False)
    if environment.runtime_trace_volume:
        _docker(
            "volume", "rm", environment.runtime_trace_volume, check=False, timeout=30
        )
    environment.runtime_container = ""
    environment.runtime_trace_volume = ""
    environment.runtime_trace_path = ""
    environment.runtime_endpoints = {}
    # Keep the runner attached while the scenario is graded against the real datastore. The
    # worker is gone, but post-call state checks still need the run's private network. ``reset``
    # and ``stop`` own the eventual network detach together with infrastructure teardown.
    environment.save(destination)
    return True


def stop(destination: str | Path) -> bool:
    """Tear down the exact project recorded for a session, including its test data."""
    destination = Path(destination)
    environment = ProvisionedEnvironment.load(destination)
    if environment is None:
        return False
    if environment.runtime_container:
        stop_runtime(destination)
        environment = ProvisionedEnvironment.load(destination) or environment
    _detach_runner_network(environment)
    _remove_leftover_job_directories(environment.project)
    # Tear down by project name with no file: Compose parses and interpolates nothing, so this
    # call (the only one the sandbox server makes in its own process, which holds controller
    # credentials) needs no job value and no ``--file``.
    _run(
        environment,
        "down",
        "--volumes",
        "--remove-orphans",
        check=False,
        timeout=120,
        teardown=True,
    )
    _remove_empty_project_default_network(environment.project)
    environment.running = False
    environment.save(destination)
    return True
