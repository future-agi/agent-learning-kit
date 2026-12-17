"""The rules a submitted Compose file has to pass before any container is created from it.

They take a rendered config and the job's folders, and raise ``ProvisionError`` naming each
refused setting."""

from __future__ import annotations

import csv
import json
import logging
import os
import posixpath
import re
import socket
import stat
from collections.abc import Sequence
from typing import Any

logger = logging.getLogger(__name__)

# Added by ``_config`` to the render it returns: the ``env_file`` paths of each service, read
# from a render that does not resolve them. Not a Compose key; it never reaches ``compose run``.
_ENV_FILES_KEY = "x-alk-env-files"
# Services whose Compose files (the file, the override and what they include or extend) name an
# ``env_file``, read from the files themselves. ``*`` stands for a file that could not be parsed
# but names one. Like ``_ENV_FILES_KEY`` it is the harness's own and never reaches the run.
_ENV_FILE_DECLARED_KEY = "x-alk-env-file-declared"
# The files the project itself is read from (Compose files and their ``.env``), and what in them
# is refused outright. The harness's own, like the two above.
_MODEL_FILES_KEY = "x-alk-model-files"
_FILE_REFUSALS_KEY = "x-alk-file-refusals"
_HARNESS_KEYS = (
    _ENV_FILES_KEY,
    _ENV_FILE_DECLARED_KEY,
    _MODEL_FILES_KEY,
    _FILE_REFUSALS_KEY,
)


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


def _run_folders() -> frozenset[str]:
    """``/run`` and ``/var/run`` as spelled and as resolved on this host (they are one place)."""
    return frozenset(
        {"/run", "/var/run", os.path.realpath("/run"), os.path.realpath("/var/run")}
    )


def _is_unix_socket(path: str) -> bool:
    try:
        return stat.S_ISSOCK(os.stat(path).st_mode)
    except (OSError, ValueError):
        return False


def _is_daemon_socket_path(path: str) -> bool:
    # ``/var/run`` is ``/run`` on a Linux host, so read both spellings of the same place.
    lexical = re.sub(r"^/var/run(?=/|$)", "/run", path)
    return (
        path in _docker_socket_paths()
        or lexical in _docker_socket_paths()
        or bool(_ROOTLESS_SOCKET.match(lexical))
        or any(
            candidate == folder or candidate.startswith(folder + "/")
            for candidate in (path, lexical)
            for folder in _run_folders()
        )
        or posixpath.basename(path).lower().endswith(".sock")
        or _is_unix_socket(path)
    )


def _bind_source(volume: Any, root: str | None = None) -> str | None:
    """The host path a bind (long or short form) names, or None for any other mount.

    ``root`` is the job's source; a relative source is read from there.
    """
    if isinstance(volume, dict):
        if str(volume.get("type") or "bind") != "bind":
            return None
        source = str(volume.get("source") or "")
    else:
        source = str(volume).split(":", 1)[0]
    if not source.startswith("/"):
        if root is None or not source:
            return None
        source = posixpath.join(root, source)
    return source


def _clean(path: str) -> str:
    return posixpath.normpath(re.sub(r"/{2,}", "/", path))


def _resolved(path: str) -> str | None:
    """The real path of ``path``, or None where it cannot be followed. A part that does not exist
    stands as written."""
    done, links = "/", 0
    parts = posixpath.join(os.getcwd(), path).split("/")[::-1]
    while parts:
        part = parts.pop()
        if part in ("", "."):
            continue
        if part == "..":
            done = posixpath.dirname(done)
            continue
        step = posixpath.join(done, part)
        # Nothing under the kernel's folders is followed.
        if any(step == top or step.startswith(top + "/") for top in _KERNEL_FOLDERS):
            return None
        try:
            if not stat.S_ISLNK(os.lstat(step).st_mode):
                done = step
                continue
            target = os.readlink(step)
        except FileNotFoundError:
            done = step
            continue
        except (OSError, ValueError):
            return None
        links += 1
        if links > _MAX_LINKS:
            return None
        if target.startswith("/"):
            done = "/"
        parts.extend(target.split("/")[::-1])
    return done


def _readings(path: str) -> tuple[str, str] | None:
    """Where ``path`` leads as the system follows it, and with each ``..`` folded first, as some
    tools read it; None when either cannot be followed."""
    followed = _resolved(path)
    folded = _resolved(posixpath.normpath(path))
    if followed is None or folded is None:
        return None
    return followed, folded


# Folders the kernel fills; none of them is a job's to mount.
_KERNEL_FOLDERS = ("/proc", "/sys")
# As many links as Linux follows in one path.
_MAX_LINKS = 40


def _mounts_kernel_folder(volume: Any, root: str | None = None) -> bool:
    """True for a bind whose source is ``/proc`` or ``/sys`` or beneath either, as spelled or once
    resolved, and for a source that cannot be resolved."""
    source = _bind_source(volume, root)
    if source is None:
        return False
    readings = _readings(source)
    return readings is None or any(
        path == folder or path.startswith(folder + "/")
        for path in (_clean(source), *map(_clean, readings))
        for folder in _KERNEL_FOLDERS
    )


def _mounts_docker_socket(volume: Any, root: str | None = None) -> bool:
    """True for a bind (long or short form) whose source, as written or resolved, is a runtime
    socket or a folder that holds one: ``/run`` and ``/var/run`` and everything beneath them, any
    name ending in ``.sock``, and any path that is a Unix socket on this host.
    """
    if not isinstance(volume, dict) and "docker.sock:" in str(volume):
        return True
    source = _bind_source(volume, root)
    if source is None:
        return False
    readings = _readings(source)
    return readings is None or any(
        _is_daemon_socket_path(_clean(path)) for path in (source, *readings)
    )


# Deny by default: a service field this list does not name is refused, so a field added to
# Compose later cannot reach the host unnoticed. Keys the function value-checks below
# (network_mode, pid, ipc, uts, userns_mode, cgroup, volumes_from, security_opt, build, deploy,
# logging, volumes, env_file, post_start, pre_stop) are listed; privileged and devices are refused
# outright and are not.
_ALLOWED_SERVICE_FIELDS = frozenset(
    {
        "image",
        "platform",
        "build",
        "command",
        "entrypoint",
        "environment",
        "env_file",
        "working_dir",
        "user",
        "group_add",
        "depends_on",
        "healthcheck",
        "volumes",
        "ports",
        "expose",
        "restart",
        "init",
        "stop_grace_period",
        "stop_signal",
        "read_only",
        "tmpfs",
        "shm_size",
        "ulimits",
        "mem_limit",
        "mem_reservation",
        "memswap_limit",
        "mem_swappiness",
        "cpus",
        "cpu_shares",
        "cpu_quota",
        "cpu_period",
        "cpuset",
        "pids_limit",
        "networks",
        "hostname",
        "domainname",
        "mac_address",
        "dns",
        "dns_opt",
        "dns_search",
        "labels",
        "logging",
        "extra_hosts",
        "container_name",
        "deploy",
        "cap_drop",
        "profiles",
        "links",
        "scale",
        "pull_policy",
        "tty",
        "stdin_open",
        "post_start",
        "pre_stop",
        "attach",
        "develop",
        "network_mode",
        "pid",
        "ipc",
        "uts",
        "userns_mode",
        "cgroup",
        "volumes_from",
        "security_opt",
        "secrets",
        "configs",
        "blkio_config",
        "cpu_count",
        "cpu_percent",
        "cpu_rt_runtime",
        "cpu_rt_period",
    }
)


# Compose's ``build`` fields. A name not here is refused; the ones that read the host or the
# network are value-checked in ``_build_violations``.
_ALLOWED_BUILD_FIELDS = frozenset(
    {
        "context",
        "dockerfile",
        "dockerfile_inline",
        "target",
        "args",
        "network",
        "labels",
        "platforms",
        "tags",
        "pull",
        "no_cache",
        "shm_size",
        "ulimits",
        "extra_hosts",
        "additional_contexts",
        "cache_from",
        "cache_to",
        "secrets",
        "ssh",
        "privileged",
        "entitlements",
        "provenance",
        "sbom",
    }
)


def _host_path(volume: Any) -> str | None:
    """The host path a mount takes, as Compose reads it: a bind's source. None for a named or
    unnamed volume and for tmpfs."""
    if isinstance(volume, dict):
        if str(volume.get("type") or "bind") != "bind":
            return None
        return str(volume.get("source") or "")
    source, separator, _ = str(volume).partition(":")
    if not separator or not source.startswith(("/", ".", "~")):
        return None
    return source


def _is_read_only(volume: Any) -> bool:
    if isinstance(volume, dict):
        return volume.get("read_only") is True
    parts = str(volume).split(":")
    return len(parts) > 2 and "ro" in parts[2].split(",")


def _may_bind(source: str, roots: tuple[str, ...]) -> bool:
    """A bind takes the job's own folders, or ``/dev/null``, which repositories use as a
    placeholder for a credential file."""
    if source == "/dev/null":
        return _readings(source) == (source, source)
    return bool(roots) and not source.startswith("~") and _inside_source(source, roots)


def _covers(outer: str, inner: str) -> bool:
    return inner == outer or inner.startswith(outer.rstrip("/") + "/")


def _runner_mounts() -> list[dict[str, Any]] | None:
    """The mounts of the container the harness runs in, asked of Docker now; None when the answer
    cannot be had or read, with the category logged."""
    from .provision import ProvisionError, _docker

    configured = os.environ.get("ALK_RUNNER_CONTAINER", "").strip()
    runner = socket.gethostname() if configured == "self" else configured
    try:
        mounts = json.loads(
            _docker("inspect", "--format", "{{json .Mounts}}", runner, timeout=30)
        )
    except (ProvisionError, ValueError) as exc:
        category = (
            "docker inspect failed"
            if isinstance(exc, ProvisionError)
            else "answer not readable"
        )
        logger.warning(
            "runner container mounts not read (%s); check ALK_RUNNER_CONTAINER", category
        )
        return None
    if not isinstance(mounts, list) or not all(isinstance(m, dict) for m in mounts):
        logger.warning(
            "runner container mounts not read (answer not readable); "
            "check ALK_RUNNER_CONTAINER"
        )
        return None
    return mounts


def _shown_on_docker_host(path: str, mounts: list[dict[str, Any]]) -> bool:
    """True when the deepest mount over ``path`` is a bind from the same path on the Docker host
    and no other mount sits inside it."""
    covering: list[tuple[str, dict[str, Any]]] = []
    for mount in mounts:
        destination = posixpath.normpath(str(mount.get("Destination") or ""))
        if not destination.startswith("/"):
            continue
        if destination != path and _covers(path, destination):
            return False
        if _covers(destination, path):
            covering.append((destination, mount))
    if not covering:
        return False
    destination, mount = max(covering, key=lambda item: len(item[0]))
    source = posixpath.normpath(str(mount.get("Source") or ""))
    return str(mount.get("Type") or "") == "bind" and source == destination


def _folders_shown_on_docker_host(roots: tuple[str, ...]) -> bool | None:
    """Docker reads a bind's source on its own host. Outside a runner container that is the path
    this module checked; inside one, each of the job's folders, as given and as resolved, must be
    shown to sit at the same path there. Asked each time, never stored. None when the runner's
    mounts cannot be read, which is not the same as a folder that is not shown."""
    if not os.environ.get("ALK_RUNNER_CONTAINER", "").strip():
        return True
    mounts = _runner_mounts()
    if mounts is None:
        return None
    if not roots:
        return False
    return all(
        _shown_on_docker_host(path, mounts)
        for root in roots
        for path in {posixpath.normpath(root), os.path.realpath(root)}
    )


def _names_a_file(entry: Any, defined: Any) -> bool:
    reference = entry.get("source") if isinstance(entry, dict) else entry
    spec = defined.get(str(reference)) if isinstance(defined, dict) else None
    return isinstance(spec, dict) and bool(spec.get("file"))


_REMOTE_PREFIXES = ("github.com/", "git@")


def _inside_source(path: Any, roots: tuple[str, ...], base: str | None = None) -> bool:
    """True when ``path`` resolves inside one of the job's folders (its source, then the folder of
    its compose file). A relative path is read from ``base``, a folder of the first root. A URL,
    or a name Compose reads as a remote repository, is never inside, and with no folder given
    nothing absolute is."""
    text = str(path)
    # A path with a variable is refused, as an ``env_file`` path is.
    if not text or "$" in text or "$" in (base or ""):
        return False
    if "://" in text or text.lower().startswith(_REMOTE_PREFIXES):
        return False
    anchor = roots[0] if roots else "/.alk-no-source"
    readings = _readings(posixpath.join(anchor, base or "", text))
    tops = [os.path.realpath(top) for top in roots or (anchor,)]
    return readings is not None and all(
        any(path == top or path.startswith(top.rstrip("/") + "/") for top in tops)
        for path in readings
    )


def _cache_fields(entry: Any) -> dict[str, str] | None:
    """A cache entry's fields by lower-cased name, or None when it is not one readable record."""
    if isinstance(entry, dict):
        pairs = [(str(name), str(value)) for name, value in entry.items()]
    else:
        # The builder reads an entry as a CSV record, so a field may be quoted and spaces around
        # a name or value do not count; its names are case-insensitive.
        if "\r" in str(entry) or "\n" in str(entry):
            return None
        try:
            record = next(csv.reader([str(entry)], skipinitialspace=True), [])
        except csv.Error:
            return None
        pairs = [tuple(field.split("=", 1)) for field in record if "=" in field]
    return {name.strip().lower(): value.strip() for name, value in pairs}


def _cache_path(entry: Any, key: str) -> str | None:
    """The host path of a ``type=local`` cache entry: ``src`` is read, ``dest`` written."""
    fields = _cache_fields(entry)
    if fields is None or fields.get("type", "").lower() != "local":
        return None
    return fields.get(key, "")


def _holds_a_link(folder: str) -> bool:
    """True when anything below ``folder`` is a link, or cannot be listed."""
    failed: list[OSError] = []
    for top, folders, files in os.walk(folder, onerror=failed.append):
        if any(os.path.islink(os.path.join(top, name)) for name in folders + files):
            return True
    return any(not isinstance(error, FileNotFoundError) for error in failed)


def _cache_path_is_outside(entry: Any, key: str, roots: tuple[str, ...]) -> bool:
    """A local cache must be a folder of the job with no link below it."""
    if _cache_fields(entry) is None:
        return True
    path = _cache_path(entry, key)
    if path is None:
        return False
    return not _inside_source(path, roots) or _holds_a_link(
        posixpath.join(roots[0] if roots else "/.alk-no-source", path)
    )


def _names_own_file(
    entry: Any, defined: Any, roots: tuple[str, ...], *, inline: bool = False
) -> bool:
    """True when a ``secrets`` or ``configs`` entry names a top-level spec that is the job's own:
    a ``file`` inside its folders or, where ``inline`` allows it, the spec's own ``content``.
    ``environment`` reads the harness's variables and ``external`` something made elsewhere."""
    reference = entry.get("source") if isinstance(entry, dict) else entry
    spec = defined.get(str(reference)) if isinstance(defined, dict) else None
    if not isinstance(spec, dict) or spec.get("environment") or spec.get("external"):
        return False
    if spec.get("file"):
        return _inside_source(spec["file"], roots)
    return inline and "content" in spec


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
    # A secret from the harness's environment or from a host file outside the source would be
    # readable from a RUN step.
    secrets = build.get("secrets") or []
    if not isinstance(secrets, list) or not all(
        _names_own_file(entry, config.get("secrets"), roots) for entry in secrets
    ):
        found.append(f"{name}: build.secrets")
    for key, path_key in (("cache_from", "src"), ("cache_to", "dest")):
        entries = build.get(key) or []
        if isinstance(entries, (str, dict)):
            entries = [entries]
        if not isinstance(entries, list) or any(
            _cache_path_is_outside(entry, path_key, roots) for entry in entries
        ):
            found.append(f"{name}: build.{key}")
    return found


def _build_paths(build: Any) -> list[str]:
    """The host paths a ``build`` reads or writes."""
    if isinstance(build, str):
        build = {"context": build}
    if not isinstance(build, dict):
        return []
    context = str(build.get("context") or ".")
    paths = [context]
    if build.get("dockerfile"):
        paths.append(posixpath.join(context, str(build["dockerfile"])))
    contexts = build.get("additional_contexts") or {}
    if isinstance(contexts, list):
        contexts = dict(
            str(item).split("=", 1) for item in contexts if "=" in str(item)
        )
    if isinstance(contexts, dict):
        paths.extend(
            str(value)
            for value in contexts.values()
            if not str(value).startswith(("service:", "docker-image://"))
        )
    for key, path_key in (("cache_from", "src"), ("cache_to", "dest")):
        entries = build.get(key) or []
        for entry in entries if isinstance(entries, list) else [entries]:
            if (path := _cache_path(entry, path_key)) is not None:
                paths.append(path)
    return paths


def _writable_mount_violations(
    config: dict[str, Any], roots: tuple[str, ...]
) -> list[str]:
    """Refuse a writable bind that holds anything else the project reads. Services may share one
    writable folder, but not mount something from inside another's."""
    if not roots:
        return []
    read = [str(path) for path in config.get(_MODEL_FILES_KEY) or ()]
    for key in ("secrets", "configs"):
        specs = config.get(key)
        for spec in specs.values() if isinstance(specs, dict) else ():
            if isinstance(spec, dict) and spec.get("file"):
                read.append(str(spec["file"]))
    mounts: list[tuple[str, str, bool]] = []
    for name, service in config["services"].items():
        for volume in service.get("volumes") or []:
            if source := _host_path(volume):
                mounts.append((name, source, not _is_read_only(volume)))
        read.extend(_env_file_paths(service.get("env_file")))
        read.extend(_env_file_paths((config.get(_ENV_FILES_KEY) or {}).get(name)))
        read.extend(_build_paths(service.get("build")))

    def places(path: str) -> tuple[str, ...]:
        return _readings(posixpath.join(roots[0], path)) or ()

    read_at = {place for path in read for place in places(path)}
    mounted_at = {place for _, source, _ in mounts for place in places(source)}
    found = []
    for name, source, writable in mounts:
        if not writable:
            continue
        for top in places(source):
            below = top.rstrip("/") + "/"
            if top in read_at or any(
                place.startswith(below) for place in read_at | mounted_at
            ):
                found.append(f"{name}: writable mount holds a path the project reads")
                break
    return found


_MAX_ULIMIT = 1_048_576


def _named_inside_project(image: Any, project: str | None) -> bool:
    """Whether a name a build tags stays under the job's own project name.

    The daemon may serve other jobs and the harness's own images, so a built image may only take a
    name no other project can use: ``<project>-...`` or ``<project>/...``. Without a project, no
    explicit name is accepted.
    """
    if not project:
        return False
    name = str(image or "").split("@")[0].lower()
    head, _, tail = name.rpartition("/")
    repository = f"{head}/{tail.split(':')[0]}" if head else tail.split(":")[0]
    project = project.lower()
    return repository.startswith((f"{project}-", f"{project}/"))


def _ulimits_are_modest(ulimits: Any) -> bool:
    """Open files and processes, each a positive number up to a ceiling."""
    if not ulimits:
        return True
    if not isinstance(ulimits, dict):
        return False
    for name, limit in ulimits.items():
        values = list(limit.values()) if isinstance(limit, dict) else [limit]
        if name not in ("nofile", "nproc") or not all(
            _is_count(value, _MAX_ULIMIT) for value in values
        ):
            return False
    return True


def _is_count(value: Any, ceiling: int | None = None) -> bool:
    """True for a whole number above zero (and up to ``ceiling``), as a number or its text."""
    try:
        number = int(str(value))
    except ValueError:
        return False
    return number > 0 and (ceiling is None or number <= ceiling)


def _resource_violations(
    name: str, service: dict[str, Any], project: str | None = None
) -> list[str]:
    """Limits and addresses that would act on the whole host."""
    found = []
    build = service.get("build")
    built = build.get("ulimits") if isinstance(build, dict) else None
    if not _ulimits_are_modest(service.get("ulimits")) or not _ulimits_are_modest(
        built
    ):
        found.append(f"{name}: ulimits")
    deploy = service.get("deploy")
    resources = (deploy.get("resources") if isinstance(deploy, dict) else None) or {}
    limits = (resources.get("limits") if isinstance(resources, dict) else None) or {}
    pids = [service.get("pids_limit")]
    if isinstance(limits, dict):
        pids.append(limits.get("pids"))
    if any(value is not None and not _is_count(value) for value in pids):
        found.append(f"{name}: pids_limit")
    networks = service.get("networks")
    for entry in networks.values() if isinstance(networks, dict) else ():
        if isinstance(entry, dict) and any(
            entry.get(key) for key in ("ipv4_address", "ipv6_address", "link_local_ips")
        ):
            found.append(f"{name}: fixed network address")
            break
    if build is not None:
        tags = (build.get("tags") if isinstance(build, dict) else None) or []
        names = [service.get("image"), *(tags if isinstance(tags, list) else [tags])]
        if any(image and not _named_inside_project(image, project) for image in names):
            found.append(f"{name}: built image name outside the project")
    return found


_HARDENING_SECURITY_OPTIONS = frozenset(
    {"no-new-privileges", "no-new-privileges:true", "no-new-privileges=true"}
)
_ALLOWED_DEPLOY_FIELDS = frozenset(
    {
        "mode",
        "replicas",
        "labels",
        "update_config",
        "rollback_config",
        "restart_policy",
        "placement",
        "endpoint_mode",
        "resources",
    }
)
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
            if field
            not in allowed[key] | ({"devices"} if key == "reservations" else set())
            and not field.startswith("x-")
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


def _validate_compose_security(
    config: dict[str, Any],
    source: str | os.PathLike[str] | Sequence[str | os.PathLike[str]] | None = None,
    project: str | None = None,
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
    shown: list[bool | None] = []

    def not_on_docker_host(label: str) -> str | None:
        if not shown:
            shown.append(_folders_shown_on_docker_host(roots))
        if shown[0] is None:
            return (
                f"{label} not checked: the runner container could not be inspected "
                "(check ALK_RUNNER_CONTAINER)"
            )
        if shown[0] is False:
            return f"{label} not shown at the same path on the Docker host"
        return None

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
            donor = str(entry)
            if donor.startswith("container:"):
                violations.append(f"{name}: volumes_from outside the project")
                continue
            for suffix in (":ro", ":rw"):
                if donor.endswith(suffix):
                    donor = donor[: -len(suffix)]
                    break
            if donor not in services:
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
        # Both are mounted into the running container.
        for key in ("secrets", "configs"):
            entries = service.get(key) or []
            if not isinstance(entries, list) or not all(
                _names_own_file(entry, config.get(key), roots, inline=key == "configs")
                for entry in entries
            ):
                violations.append(f"{name}: {key}")
            elif any(_names_a_file(entry, config.get(key)) for entry in entries):
                if refusal := not_on_docker_host(f"{name}: {key} file"):
                    violations.append(refusal)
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
        violations.extend(_resource_violations(name, service, project))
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
        # Fail closed: when the files themselves name an env_file for this service and no path
        # was recorded for it, the unresolved render did not show what Compose read.
        declared = config.get(_ENV_FILE_DECLARED_KEY) or ()
        if (name in declared or "*" in declared) and not env_files:
            violations.append(f"{name}: env_file could not be checked")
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
            source_path = _host_path(volume)
            if source_path is not None and not _may_bind(source_path, roots):
                violations.append(f"{name}: mount outside the project")
            elif source_path is not None and source_path != "/dev/null":
                if refusal := not_on_docker_host(f"{name}: bind"):
                    violations.append(refusal)
            if _mounts_kernel_folder(volume, root):
                violations.append(f"{name}: /proc or /sys mount")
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
    violations.extend(_writable_mount_violations(config, roots))
    violations.extend(str(refusal) for refusal in config.get(_FILE_REFUSALS_KEY) or ())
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
        # Docker chooses the addressing.
        for field in ("ipam", "enable_ipv6"):
            if spec.get(field):
                violations.append(f"network {key}: {field}")
    if violations:
        # ``provision`` imports this module, so its error type is read here.
        from .provision import ProvisionError

        raise ProvisionError(
            "submitted Compose requests forbidden host access: "
            + ", ".join(violations)
            + (_NETWORK_HINT if network_rule_failed else "")
        )
