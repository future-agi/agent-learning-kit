"""Files in a folder a customer process's user owns, which the harness writes or reads back.

The harness can write and read almost anywhere. Under per-user isolation the folder that holds a
process's log or receipt belongs to that process's user, and every world shares it: a process of
that user can leave a symlink, a FIFO or a hard link to another file where the harness expects
its own file. So the harness never opens one through a link. A write replaces whatever is there
with a fresh file; a read of anything but a regular file of its own fails like a missing file.
Giving such a folder to that user walks it by descriptor, so it never enters a link either.
"""

from __future__ import annotations

import errno
import hashlib
import os
import shutil
import stat
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Protocol

# O_NONBLOCK: opening a FIFO blocks until the other end opens, and nobody ever would.
_NO_LINK = os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_MARK_TAIL_BYTES = 1024
_NON_REGULAR_FILE_ERROR = "not a folder, file or link"


def is_non_regular_file_error(exc: OSError) -> bool:
    """Return True when ``copy_tree`` refused a non-regular entry (such as a FIFO or socket)."""
    return exc.errno == errno.EPERM and exc.strerror == _NON_REGULAR_FILE_ERROR


def _own_file(fd: int) -> bool:
    info = os.fstat(fd)
    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1


def open_log(path: Path) -> BinaryIO:
    """``path``, empty and open for writing, as a fresh file when anything else was there.

    It truncates only after the checks: truncating through a hard link empties the file it
    points to.
    """
    flags = os.O_WRONLY | os.O_CREAT | _NO_LINK
    try:
        fd = os.open(path, flags, 0o666)
    except OSError as exc:
        # ELOOP: a symlink. ENXIO: a FIFO or a socket.
        if exc.errno not in (errno.ELOOP, errno.ENXIO):
            raise
    else:
        if _own_file(fd):
            os.ftruncate(fd, 0)
            os.set_blocking(fd, True)
            return os.fdopen(fd, "wb")
        os.close(fd)
    path.unlink()
    fd = os.open(path, flags | os.O_EXCL, 0o666)
    os.set_blocking(fd, True)
    return os.fdopen(fd, "wb")


def _write_exclusive(path: Path, content: bytes, mode: int) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NO_LINK, 0o600)
    try:
        os.set_blocking(fd, True)
        view = memoryview(content)
        while view:
            view = view[os.write(fd, view) :]
        os.fchmod(fd, mode)
    finally:
        os.close(fd)


def overwrite_own_file(path: Path, content: bytes) -> None:
    """Overwrite an existing regular file owned by this process's UID, never through a link.

    Opens without ``O_CREAT`` and without ``O_TRUNC`` first so neither a symlink nor a hard link
    to another file is ever created or truncated. Refuses non-regular files, hard-linked files
    (``st_nlink != 1``), and files owned by another UID with ``OSError(EPERM)``.
    """
    fd = os.open(path, os.O_WRONLY | _NO_LINK)
    try:
        info = os.fstat(fd)
        if not (
            stat.S_ISREG(info.st_mode)
            and info.st_nlink == 1
            and info.st_uid == os.geteuid()
        ):
            raise OSError(errno.EPERM, "not a harness-owned regular file", str(path))
        os.ftruncate(fd, 0)
        os.set_blocking(fd, True)
        view = memoryview(content)
        while view:
            view = view[os.write(fd, view) :]
    finally:
        os.close(fd)


def place_file(
    path: Path, content: bytes, mode: int, *, verify_content: bool = False
) -> None:
    """Write ``content`` to ``path`` as a fresh file of ``mode``, never through a link.

    A regular file of its own already at ``path`` is kept as it is when ``verify_content``
    is false, or when ``verify_content`` is true and both its exact bytes and permission bits
    match ``content`` and ``mode``. When ``verify_content`` is true and an existing regular
    file's content or permissions differ, the harness replaces it with a fresh verified file
    (or raises ``OSError`` if replacement is not possible). Anything else there, a link above
    all, is refused with ``OSError`` and left untouched.
    """
    try:
        _write_exclusive(path, content, mode)
        return
    except FileExistsError:
        pass
    try:
        existing_fd = os.open(path, os.O_RDONLY | _NO_LINK)
    except OSError:
        raise OSError(errno.EPERM, "not a regular file of its own", str(path)) from None
    try:
        info = os.fstat(existing_fd)
        if not (stat.S_ISREG(info.st_mode) and _not_linked_elsewhere(info)):
            raise OSError(errno.EPERM, "not a regular file of its own", str(path))
        if not verify_content:
            return
        chunks: list[bytes] = []
        remaining = len(content) + 1
        while remaining > 0:
            chunk = os.read(existing_fd, min(remaining, 65536))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        existing_bytes = b"".join(chunks)
        if existing_bytes == content and (stat.S_IMODE(info.st_mode) & 0o777) == (mode & 0o777):
            return
    finally:
        os.close(existing_fd)
    path.unlink()
    _write_exclusive(path, content, mode)


def copy_tree(source: Path, destination: Path, *, ignore: frozenset[str]) -> None:
    """Copy ``source`` to a new ``destination`` by descriptor, never following a link.

    Another process may write in ``source`` while this runs. A link listed as a link is copied as
    a link; an entry listed as a folder or file that has since become a link, or anything that is
    not a folder, regular file or link, fails with ``OSError``. Names in ``ignore`` are skipped at
    every level. Copies keep their mode, made writable by their owner, and modification time.
    """
    os.mkdir(destination, 0o700)
    source_fd = os.open(source, _DIRECTORY)
    try:
        destination_fd = os.open(destination, _DIRECTORY)
        try:
            _copy_folder(source_fd, destination_fd, ignore)
        finally:
            os.close(destination_fd)
    finally:
        os.close(source_fd)


def _keep_metadata(fd: int, info: os.stat_result) -> None:
    os.fchmod(fd, stat.S_IMODE(info.st_mode) | stat.S_IWUSR)
    os.utime(fd, ns=(info.st_atime_ns, info.st_mtime_ns))


def _copy_folder(source_fd: int, destination_fd: int, ignore: frozenset[str]) -> None:
    with os.scandir(source_fd) as listing:
        entries = [(entry.name, entry.is_symlink()) for entry in listing]
    for name, is_link in entries:
        if name in ignore:
            continue
        if is_link:
            os.symlink(os.readlink(name, dir_fd=source_fd), name, dir_fd=destination_fd)
            continue
        # O_NOFOLLOW: an entry swapped for a link since the listing fails here with ELOOP.
        # Opening a Unix socket fails before fstat with EOPNOTSUPP on macOS or ENXIO on Linux.
        try:
            fd = os.open(name, os.O_RDONLY | _NO_LINK, dir_fd=source_fd)
        except OSError as exc:
            if exc.errno in (errno.ENXIO, errno.EOPNOTSUPP):
                raise OSError(errno.EPERM, _NON_REGULAR_FILE_ERROR, name) from exc
            raise
        try:
            info = os.fstat(fd)
            if stat.S_ISDIR(info.st_mode):
                os.mkdir(name, 0o700, dir_fd=destination_fd)
                child = os.open(name, _DIRECTORY, dir_fd=destination_fd)
                try:
                    _copy_folder(fd, child, ignore)
                    _keep_metadata(child, info)
                finally:
                    os.close(child)
            elif stat.S_ISREG(info.st_mode):
                os.set_blocking(fd, True)
                out = os.open(
                    name,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NO_LINK,
                    0o600,
                    dir_fd=destination_fd,
                )
                try:
                    with os.fdopen(fd, "rb", closefd=False) as reader:
                        with os.fdopen(out, "wb", closefd=False) as writer:
                            shutil.copyfileobj(reader, writer)
                    _keep_metadata(out, info)
                finally:
                    os.close(out)
            else:
                raise OSError(errno.EPERM, _NON_REGULAR_FILE_ERROR, name)
        finally:
            os.close(fd)


def _folder(root: Path, relative: Path, *, create: bool) -> int:
    """A descriptor of ``root / relative``. Every folder below ``root`` is opened from its parent's
    descriptor and never through a link; ``create`` makes one that is missing."""
    if relative.is_absolute() or ".." in relative.parts:
        raise OSError(errno.EPERM, "not a path below its folder", str(relative))
    fd = os.open(root, _DIRECTORY)
    try:
        for part in relative.parts:
            if create:
                try:
                    os.mkdir(part, dir_fd=fd)
                except FileExistsError:
                    pass
            child = os.open(part, _DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = child
    except BaseException:
        os.close(fd)
        raise
    return fd


def _below(path: Path, beneath: Path) -> Path:
    try:
        return path.relative_to(beneath)
    except ValueError as exc:
        raise OSError(errno.EPERM, "not a path below its folder", str(path)) from exc


def make_folders(path: Path, *, beneath: Path) -> None:
    """Make ``path`` and the folders above it up to ``beneath``, never through a link."""
    os.close(_folder(beneath, _below(path, beneath), create=True))


def _open_own_readonly(path: Path, *, beneath: Path | None = None) -> int:
    folder = None
    if beneath is not None:
        folder = _folder(beneath, _below(path, beneath).parent, create=False)
    try:
        fd = os.open(
            path if folder is None else path.name,
            os.O_RDONLY | _NO_LINK,
            dir_fd=folder,
        )
    finally:
        if folder is not None:
            os.close(folder)
    try:
        if not _own_file(fd):
            raise OSError(errno.EPERM, "not a regular file of its own", str(path))
        os.set_blocking(fd, True)
    except BaseException:
        os.close(fd)
        raise
    return fd


def _pread_exact(fd: int, count: int, offset: int) -> bytes:
    chunks: list[bytes] = []
    remaining = count
    position = offset
    while remaining > 0:
        chunk = os.pread(fd, remaining, position)
        if not chunk:
            break
        chunks.append(chunk)
        position += len(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


@dataclass(frozen=True)
class FileMark:
    """Snapshot of a regular file's identity and end offset for reading only later-appended bytes."""

    file_id: tuple[int, int] | None
    size: int
    tail_sha256: str


def mark_file(path: Path, *, beneath: Path | None = None) -> FileMark:
    """Record ``path``'s current identity and end offset without following links.

    Returns an empty mark (``file_id=None``, ``size=0``) when ``path`` or an intermediate folder
    does not exist yet. Raises ``OSError`` for symlinks, FIFOs, hard links, or unreadable files.
    """
    try:
        fd = _open_own_readonly(path, beneath=beneath)
    except FileNotFoundError:
        return FileMark(file_id=None, size=0, tail_sha256="")
    try:
        info = os.fstat(fd)
        size = info.st_size
        tail_count = min(size, _MARK_TAIL_BYTES)
        tail = _pread_exact(fd, tail_count, size - tail_count) if tail_count else b""
        effective_size = (size - tail_count) + len(tail) if tail_count else 0
        digest = hashlib.sha256(tail).hexdigest() if tail else ""
        return FileMark(
            file_id=(info.st_dev, info.st_ino),
            size=effective_size,
            tail_sha256=digest,
        )
    finally:
        os.close(fd)


def read_appended_text(
    path: Path,
    mark: FileMark,
    *,
    max_bytes: int,
    beneath: Path | None = None,
) -> str:
    """Read UTF-8 text appended to ``path`` after ``mark``, bounded to ``max_bytes``.

    Reads from offset 0 when the file was created, replaced, truncated, or rewritten in place since
    ``mark``. When the newly written slice exceeds ``max_bytes``, returns the first half and last
    half (dropping any truncated leading fragment of the tail slice) joined by a newline so both
    early and late complete log lines remain visible.
    """
    if max_bytes < 2:
        raise ValueError("max_bytes must be at least 2")
    fd = _open_own_readonly(path, beneath=beneath)
    try:
        info = os.fstat(fd)
        size = info.st_size
        file_id = (info.st_dev, info.st_ino)
        start = 0
        prefix_ended_line = True
        if mark.file_id is not None and file_id == mark.file_id and size >= mark.size:
            if mark.size == 0:
                start = 0
            else:
                tail_count = min(mark.size, _MARK_TAIL_BYTES)
                prefix_tail = _pread_exact(fd, tail_count, mark.size - tail_count)
                if hashlib.sha256(prefix_tail).hexdigest() == mark.tail_sha256:
                    start = mark.size
                    prefix_ended_line = prefix_tail.endswith(b"\n")
        if size <= start:
            return ""
        delta = size - start
        if delta <= max_bytes:
            data = _pread_exact(fd, delta, start)
            if not prefix_ended_line:
                first_nl = data.find(b"\n")
                data = data[first_nl + 1 :] if first_nl != -1 else b""
        else:
            head_len = max_bytes // 2
            tail_len = max_bytes - head_len
            head = _pread_exact(fd, head_len, start)
            if not prefix_ended_line:
                first_nl = head.find(b"\n")
                head = head[first_nl + 1 :] if first_nl != -1 else b""
            last_nl = head.rfind(b"\n")
            if last_nl != -1:
                head = head[:last_nl]
            tail = _pread_exact(fd, tail_len, size - tail_len)
            newline_at = tail.find(b"\n")
            if newline_at != -1:
                tail = tail[newline_at + 1 :]
            data = (head + b"\n" + tail) if head else tail
    finally:
        os.close(fd)
    return data.decode("utf-8", errors="replace")


def read_text(path: Path, *, beneath: Path | None = None, limit: int | None = None) -> str:
    """The text of ``path``, which must be a regular file of its own, else ``OSError``.

    With ``beneath``, a folder the harness trusts, every folder between it and the file is opened
    by descriptor, never through a link. With ``limit``, a longer file is refused.
    """
    fd = _open_own_readonly(path, beneath=beneath)
    try:
        with os.fdopen(fd, "rb", closefd=False) as handle:
            data = handle.read() if limit is None else handle.read(limit + 1)
    finally:
        os.close(fd)
    if limit is not None and len(data) > limit:
        raise OSError(errno.EFBIG, f"longer than {limit} bytes", str(path))
    return data.decode("utf-8", errors="replace")


class Chown(Protocol):
    """``os.chown``'s shape: ``path`` is relative to ``dir_fd`` when one is given."""

    def __call__(
        self, path: str | Path, uid: int, gid: int, *, dir_fd: int | None = None
    ) -> None: ...


def chown_no_follow(path: str | Path, uid: int, gid: int, *, dir_fd: int | None = None) -> None:
    """Re-own ``path``; a link is re-owned itself, never what it points at."""
    os.chown(path, uid, gid, dir_fd=dir_fd, follow_symlinks=False)


def _not_linked_elsewhere(info: os.stat_result) -> bool:
    # A file with another name may be one the harness owns elsewhere: never give it away.
    return not (stat.S_ISREG(info.st_mode) and info.st_nlink > 1)


def own_tree(
    root: Path,
    *,
    uid: int,
    gid: int,
    chown: Chown = chown_no_follow,
    check: Callable[[os.stat_result], bool] = _not_linked_elsewhere,
) -> None:
    """Give ``root`` and everything in it to ``uid``:``gid``, without ever following a link.

    A process of that user may already write in the tree while this runs. Every folder is
    therefore opened from its parent's descriptor, and one swapped for a symlink is skipped,
    never entered; each entry is re-owned by name in that descriptor. Symlinks keep their
    owner, and an entry removed meanwhile is passed over. ``check`` sees every other entry
    first: False leaves it as it is, and it may raise.
    """
    descriptor = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        chown(".", uid, gid, dir_fd=descriptor)
        for _, directories, files, current in os.fwalk(
            ".", dir_fd=descriptor, follow_symlinks=False
        ):
            for name in (*directories, *files):
                try:
                    info = os.stat(name, dir_fd=current, follow_symlinks=False)
                    if stat.S_ISLNK(info.st_mode) or not check(info):
                        continue
                    chown(name, uid, gid, dir_fd=current)
                except FileNotFoundError:
                    continue  # removed while the walk ran: nothing left to give
    finally:
        os.close(descriptor)


def _group_shared_mode(st_mode: int, *, is_dir: bool) -> int:
    mode = stat.S_IMODE(st_mode)
    grant = 0o050 if is_dir else (0o040 | (0o010 if (mode & 0o100) else 0))
    # Strip setuid/setgid (0o6000) and group/other write (0o022).
    return (mode & ~0o6022) | grant


def share_tree_with_group(root: Path, *, owner_uid: int) -> None:
    """Make ``root`` and every directory or regular file inside it owned by ``owner_uid``
    group-readable (and group-traversable/executable where the owner has execute), stripping
    group/other write and setuid/setgid, without ever following a symlink or altering entries
    owned by another user.

    Modeled after ``own_tree``: walks by descriptor, checks ``lstat`` before opening so device
    nodes are never opened, opens each entry with ``O_NOFOLLOW``, verifies ``fstat`` ownership
    against ``owner_uid`` (including hard-linked files owned by ``owner_uid``, such as ``uv``'s
    hard-linked ``.venv`` entries, so setuid/write bits cannot survive via hard links), and calls
    ``os.fchmod`` on the open descriptor.
    """
    descriptor = os.open(root, _DIRECTORY)
    try:
        root_info = os.fstat(descriptor)
        if root_info.st_uid == owner_uid:
            root_mode = _group_shared_mode(root_info.st_mode, is_dir=True)
            if stat.S_IMODE(root_info.st_mode) != root_mode:
                os.fchmod(descriptor, root_mode)
        for _, directories, files, current in os.fwalk(
            ".", dir_fd=descriptor, follow_symlinks=False
        ):
            for name in (*directories, *files):
                try:
                    pre = os.stat(name, dir_fd=current, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if not (stat.S_ISDIR(pre.st_mode) or stat.S_ISREG(pre.st_mode)):
                    continue
                if pre.st_uid != owner_uid:
                    continue
                try:
                    fd = os.open(name, os.O_RDONLY | _NO_LINK, dir_fd=current)
                except FileNotFoundError:
                    continue
                except OSError as exc:
                    if exc.errno in (errno.ELOOP, errno.ENXIO, errno.EOPNOTSUPP):
                        continue
                    raise
                try:
                    info = os.fstat(fd)
                    if info.st_uid != owner_uid:
                        continue
                    if stat.S_ISDIR(info.st_mode):
                        new_mode = _group_shared_mode(info.st_mode, is_dir=True)
                    elif stat.S_ISREG(info.st_mode):
                        new_mode = _group_shared_mode(info.st_mode, is_dir=False)
                    else:
                        continue
                    if stat.S_IMODE(info.st_mode) != new_mode:
                        os.fchmod(fd, new_mode)
                finally:
                    os.close(fd)
    finally:
        os.close(descriptor)
