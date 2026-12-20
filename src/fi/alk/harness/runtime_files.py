"""Relocate build-local launchers after copying a world runtime tree."""

from __future__ import annotations

import errno
import os
import stat
from pathlib import Path

_NO_LINK = os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_MAX_RELOCATE_BYTES = 1024 * 1024


def prepare_runtime_environment(root: Path) -> dict[str, str]:
    """Keep build-downloaded assets inside the tree copied into each world."""
    state = root / ".alk-runtime"
    home = state / "home"
    cache = state / "cache"
    huggingface = cache / "huggingface"
    env = {
        "HOME": str(home),
        "XDG_CACHE_HOME": str(cache),
        "HF_HOME": str(huggingface),
        "HF_HUB_CACHE": str(huggingface / "hub"),
        "HUGGINGFACE_HUB_CACHE": str(huggingface / "hub"),
    }
    for value in env.values():
        directory = Path(value)
        if not directory.resolve().is_relative_to(root.resolve()):
            raise OSError("runtime cache directory escapes the runtime tree")
        directory.mkdir(parents=True, exist_ok=True)
    return env


def _is_relocatable_file(parent_name: str, name: str) -> bool:
    return (
        parent_name == "bin"
        or name.endswith(".pth")
        or (name.startswith("__editable__") and name.endswith("_finder.py"))
    )


def _read_regular_file(fd: int, max_bytes: int) -> bytes | None:
    os.set_blocking(fd, True)
    chunks: list[bytes] = []
    total = 0
    while total <= max_bytes:
        chunk = os.read(fd, min(65536, max_bytes + 1 - total))
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
    if total > max_bytes:
        return None
    return b"".join(chunks)


def _relocate_file(
    dir_fd: int, name: str, old_bytes: bytes, new_bytes: bytes
) -> None:
    read_fd = os.open(name, os.O_RDONLY | _NO_LINK, dir_fd=dir_fd)
    try:
        info = os.fstat(read_fd)
        if not (stat.S_ISREG(info.st_mode) and info.st_nlink == 1):
            raise OSError(errno.EPERM, "not an unlinked regular runtime file", name)
        if info.st_size > _MAX_RELOCATE_BYTES:
            return
        data = _read_regular_file(read_fd, _MAX_RELOCATE_BYTES)
    finally:
        os.close(read_fd)
    if data is None or b"\0" in data or old_bytes not in data:
        return
    updated = data.replace(old_bytes, new_bytes)
    write_fd = os.open(name, os.O_WRONLY | _NO_LINK, dir_fd=dir_fd)
    try:
        write_info = os.fstat(write_fd)
        if not (
            stat.S_ISREG(write_info.st_mode)
            and write_info.st_nlink == 1
            and write_info.st_dev == info.st_dev
            and write_info.st_ino == info.st_ino
        ):
            raise OSError(errno.EPERM, "not an unlinked regular runtime file", name)
        os.ftruncate(write_fd, 0)
        os.set_blocking(write_fd, True)
        view = memoryview(updated)
        while view:
            view = view[os.write(write_fd, view) :]
    finally:
        os.close(write_fd)


def _relocate_folder(
    dir_fd: int,
    parent_name: str,
    old: str,
    new: str,
    old_bytes: bytes,
    new_bytes: bytes,
) -> None:
    with os.scandir(dir_fd) as listing:
        entries = [
            (
                entry.name,
                entry.is_symlink(),
                entry.is_dir(follow_symlinks=False),
                entry.is_file(follow_symlinks=False),
            )
            for entry in listing
        ]
    for name, is_link, is_dir, is_file in entries:
        if is_link:
            target = os.readlink(name, dir_fd=dir_fd)
            if target == old or target.startswith(old + os.sep):
                os.unlink(name, dir_fd=dir_fd)
                os.symlink(new + target[len(old) :], name, dir_fd=dir_fd)
        elif is_dir:
            child_fd = os.open(name, _DIRECTORY, dir_fd=dir_fd)
            try:
                _relocate_folder(child_fd, name, old, new, old_bytes, new_bytes)
            finally:
                os.close(child_fd)
        elif is_file and _is_relocatable_file(parent_name, name):
            _relocate_file(dir_fd, name, old_bytes, new_bytes)


def relocate_runtime_files(build: Path, runtime: Path) -> None:
    """Redirect internal absolute links and virtualenv launchers to the private copy.

    Walks ``runtime`` by directory file descriptor without following symlinks and
    refuses hard-linked candidate files. System interpreter links stay shared.
    """
    root_fd = os.open(runtime, _DIRECTORY)
    try:
        old = str(build.resolve())
        new = str(runtime.resolve())
        _relocate_folder(
            root_fd, runtime.name, old, new, old.encode(), new.encode()
        )
    finally:
        os.close(root_fd)


def materialize_config_resources(
    root,
    config_files,
    directories,
    secrets,
    addresses,
    world_parts=None,
    *,
    protected_names=(),
):
    """Write declared dotenv files only into a private runtime copy, never a build."""
    import json

    from .contract import validate_runtime_resource_paths
    from .world_roles import WORLD_DATABASE_PARTS

    validate_runtime_resource_paths(config_files, directories)
    part_tokens = {f"{{{{{name}}}}}": name for name in WORLD_DATABASE_PARTS}
    parts = world_parts or {}
    root = root.resolve()
    rendered = {}
    environment = {}
    protected = frozenset(addresses) | frozenset(protected_names)
    for relative in [*directories, *config_files]:
        path = root / relative
        if any(
            parent.is_symlink() for parent in [path, *path.parents] if parent != root
        ):
            raise OSError("runtime resource path contains a symlink")
        if not path.resolve().is_relative_to(root):
            raise OSError("runtime resource path escapes the runtime tree")
        if relative in config_files and path.exists():
            raise OSError("runtime config would overwrite a source file")
    for relative, resource in config_files.items():
        # A value the user saved under the key beats the builder's literal, as for
        # process.environment; provisioner-owned endpoints and the world's database
        # address beat both.
        supplied = {
            name: name
            for name, value in resource.values.items()
            if "{{WORLD_" not in value
            and name not in protected
            and secrets.get(name)
        }
        values = {
            name: (
                addresses.get(name, value)
                if value == "{{WORLD_DATABASE_URL}}"
                else parts.get(part_tokens[value], value)
                if value in part_tokens
                else value
            )
            for name, value in resource.values.items()
            if name not in supplied
        }
        if any("{{WORLD_" in value for value in values.values()):
            raise OSError("runtime config database address missing")
        for name, alias in {**supplied, **resource.secret_aliases}.items():
            value = secrets.get(alias)
            if (
                not value
                or len(value.encode()) > 65536
                or any(c in value for c in "\x00\n\r")
            ):
                raise OSError("runtime config secret missing or invalid")
            values[name] = value
        for name, value in values.items():
            if "${" in value:
                raise OSError("runtime config dotenv interpolation forbidden")
            if name in environment and environment[name] != value:
                raise OSError("runtime config values conflict")
            environment[name] = value
        text = (
            "\n".join(
                key + "=" + json.dumps(value, ensure_ascii=False)
                for key, value in sorted(values.items())
            )
            + "\n"
        )
        if len(text.encode()) > 65536:
            raise OSError("runtime config file oversized")
        rendered[relative] = text
    for relative in directories:
        (root / relative).mkdir(parents=True, exist_ok=True)
    for relative, text in rendered.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w") as stream:
            stream.write(text)
    return environment
