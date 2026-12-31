"""Harbor ecosystem importer for Hugging Face Hub datasets and GitHub repositories."""

from __future__ import annotations

import base64
import binascii
import gzip
import hashlib
import io
import json
import os
import posixpath
import re
import shutil
import stat
import tarfile
import tempfile
import tomllib
import zipfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, ClassVar, Final

import jsonschema
import yaml

from fi.alk import __version__ as ALK_VERSION
from fi.alk.bench.runners._harbor_task import WITHHELD_DIRS as HARBOR_WITHHELD_DIRS
from fi.alk.bench.runners._task_images import is_pinned_image_ref
from fi.alk.envkit import files as env_files
from fi.alk.envkit import manifest as env_manifest
from fi.alk.envkit import refs as env_refs
from fi.alk.envkit.certify import (
    _HARBOR_SOLUTION_PATCHES,
    _HARBOR_SOLUTION_PY_SCRIPTS,
    _HARBOR_SOLUTION_SCRIPTS,
)
from fi.alk.harness.backends.files import secret_text
from fi.alk.harness.public_material import SECRET_CONTENT_PATTERNS

from . import register
from ._rows import MAX_IMPORT_TASKS, allocate_split_budgets, is_split_not_found
from .contracts import (
    OCI_DIGEST_RE,
    PIN_SCHEMA_ID,
    PIN_SCHEMA_PATH,
    UPSTREAM_LOCK_FILENAME,
    Ecosystem,
    Fetcher,
    ImportErrorCode,
    ImportResult,
    StorageTier,
    UpstreamImportError,
    UpstreamProbe,
    UpstreamRef,
)
from .tiers import classify_tier, normalize_spdx, require_byo_license_ack

__all__ = [
    "ANSWER_KEY",
    "BLOB_COLS",
    "ENV_HUB_REGISTRY_MIRROR_VAR",
    "MAX_FILE_BYTES",
    "MAX_IMPORT_TASKS",
    "MAX_MEMBERS",
    "MAX_TOTAL_BYTES",
    "HarborImporter",
    "unpack",
]

# Packed Harbor dataset column names (ported from fineenvs-upstream PackedHarbor + Hub conventions).
BLOB_COLS: Final[tuple[str, ...]] = (
    "task_binary",
    "task_tar",
    "environment_tar",
    "tar",
    "archive",
    "task_archive",
    "files_tar",
    "bundle",
    "files",
)
_TRACE_COLS: Final[frozenset[str]] = frozenset(
    {"conversations", "messages", "trajectory", "conversation"}
)
_ROW_ID_COLS: Final[tuple[str, ...]] = ("path", "task_id", "id", "name")
_DEFAULT_ROW_SPLITS: Final[tuple[str, ...]] = ("train", "validation", "test")
_VALID_SPLITS: Final[frozenset[str]] = frozenset({"train", "validation", "test"})

MAX_FILE_BYTES: Final[int] = 64 * 1024 * 1024  # 64 MiB per file
MAX_TOTAL_BYTES: Final[int] = 200 * 1024 * 1024  # 200 MiB total unpacked
MAX_MEMBERS: Final[int] = 20_000
_HARBOR_SAMPLE_MAX_ITEMS: Final[int] = 2_000
_READ_CHUNK_BYTES: Final[int] = 65_536

ENV_HUB_REGISTRY_MIRROR_VAR: Final[str] = "ENV_HUB_REGISTRY_MIRROR"

# Answer-like key detector ported from fineenvs-upstream catalog._masked_toml.
ANSWER_KEY: Final[re.Pattern[str]] = re.compile(
    r"(gold|answer|solution|expected|reference_output|ground_truth|oracle)",
    re.IGNORECASE,
)
_EXTRA_META_SECRET_KEYS: Final[frozenset[str]] = frozenset(
    {"flag", "secret", "secret_token"}
)
_TOML_KEY_RE: Final[re.Pattern[str]] = re.compile(r"^(\s*)([\w.\-\"']+)(\s*=\s*)(.*)$")
_TOML_TABLE_RE: Final[re.Pattern[str]] = re.compile(
    r"^\s*\[\[?\s*([^\[\]]+?)\s*\]\]?\s*(#.*)?$"
)
_CONTROL_CHAR_RE: Final[re.Pattern[str]] = re.compile(r"[\x00-\x1f\x7f]")
_HARBOR_TASKS_TOML_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?:.+/)?tasks/[^/]+/task\.toml$"
)
_SLUG_STRIP_RE: Final[re.Pattern[str]] = re.compile(r"[^a-z0-9]+")
_TASK_ID_CLEAN_RE: Final[re.Pattern[str]] = re.compile(r"[^A-Za-z0-9._-]+")
_FROM_LINE_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?P<prefix>\s*FROM\s+(?:--\S+\s+)*)(?P<image>\S+)(?P<suffix>.*)$",
    re.IGNORECASE,
)
_AS_STAGE_RE: Final[re.Pattern[str]] = re.compile(
    r"\s+AS\s+(?P<stage>[A-Za-z0-9._-]+)\b",
    re.IGNORECASE,
)
_DOCKER_INSTR_RE: Final[re.Pattern[str]] = re.compile(
    r"^\s*(?P<cmd>[A-Za-z]+)\b",
)
_COPY_FROM_FLAG_RE: Final[re.Pattern[str]] = re.compile(
    r"(?P<prefix>(?:^|\s)--from=)(?P<quote>[\"']?)(?P<image>[^\s\"'\\]+)(?P=quote)",
    re.IGNORECASE,
)
_RUN_MOUNT_FLAG_RE: Final[re.Pattern[str]] = re.compile(
    r"(?P<prefix>(?:^|\s)--mount=)(?P<spec>[^\s\\]+)",
    re.IGNORECASE,
)
_MOUNT_FROM_KV_RE: Final[re.Pattern[str]] = re.compile(
    r"(?P<sep>^|,)(?P<key>from=)(?P<quote>[\"']?)(?P<image>[^,\"'\s\\]+)(?P=quote)",
    re.IGNORECASE,
)
_COMPOSE_FILENAMES: Final[frozenset[str]] = frozenset(
    {
        "docker-compose.yml",
        "docker-compose.yaml",
        "compose.yml",
        "compose.yaml",
    }
)
_COMPOSE_IMAGE_LINE_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?P<prefix>\s*(?:-\s+)?image\s*:\s*)(?P<quote>[\"']?)(?P<image>[^#\"'\r\n]+?)(?P=quote)(?P<suffix>\s*(?:#.*)?)$"
)

_SKIPPED_REPO_DIRS: Final[frozenset[str]] = env_files.SKIPPED_DIR_NAMES
_SKIPPED_REPO_FILES: Final[frozenset[str]] = env_files.SKIPPED_FILE_NAMES
_SKIPPED_REPO_SUFFIXES: Final[tuple[str, ...]] = env_files.SKIPPED_FILE_SUFFIXES

_LICENSE_FILENAMES: Final[tuple[str, ...]] = (
    "LICENSE",
    "LICENSE.txt",
    "LICENSE.md",
    "LICENCE",
    "UPSTREAM_LICENSE",
)
_NOTICE_FILENAMES: Final[tuple[str, ...]] = (
    "NOTICE",
    "NOTICE.txt",
    "NOTICE.md",
    "UPSTREAM_NOTICE",
)

_HARBOR_TEST_MARKERS: Final[tuple[str, ...]] = (
    "tests/test.sh",
    "tests/test_outputs.py",
    "verifier/tests/test_outputs.py",
    "verifier/flag.sha256",
    "verifier/flag.json",
)
_HARBOR_SOLUTION_CANDIDATES: Final[tuple[str, ...]] = (
    *_HARBOR_SOLUTION_SCRIPTS,
    *_HARBOR_SOLUTION_PATCHES,
    *_HARBOR_SOLUTION_PY_SCRIPTS,
)


@dataclass(frozen=True)
class _RawHarborTask:
    task_id: str
    files: dict[str, bytes]
    explicit_split: str | None = None
    row_split: str | None = None


@dataclass(frozen=True)
class _MaterializedTask:
    task_id: str
    split: str
    files: dict[str, bytes]


# ---------------------------------------------------------------------------
# Path safety & hardened archive unpacker
# ---------------------------------------------------------------------------


def _validate_archive_path(raw_path: str, *, allow_dot: bool = False) -> str:
    """Validate an archive or upstream POSIX path (fail-closed against traversal/absolute)."""
    if not isinstance(raw_path, str) or not raw_path:
        raise UpstreamImportError(
            ImportErrorCode.PATH_UNSAFE,
            f"Empty or non-string path in Harbor archive: {raw_path!r}.",
            "Ensure every file entry uses a clean relative POSIX path.",
        )
    if _CONTROL_CHAR_RE.search(raw_path) or "\\" in raw_path:
        raise UpstreamImportError(
            ImportErrorCode.PATH_UNSAFE,
            f"Unsafe characters or backslash in Harbor path: {raw_path!r}.",
            "Remove control characters and backslashes from upstream archive paths.",
        )
    if raw_path.startswith("/") or re.match(r"^[A-Za-z]:", raw_path):
        raise UpstreamImportError(
            ImportErrorCode.PATH_UNSAFE,
            f"Absolute path not allowed in Harbor archive: {raw_path!r}.",
            "All Harbor task paths must be relative to the task root.",
        )
    raw_segments = raw_path.split("/")
    if ".." in raw_segments:
        raise UpstreamImportError(
            ImportErrorCode.PATH_UNSAFE,
            f"Parent directory traversal ('..') not allowed in Harbor path: {raw_path!r}.",
            "Remove '..' traversal segments from upstream archive members.",
        )
    cleaned_segments = [seg for seg in raw_segments if seg not in ("", ".")]
    if not cleaned_segments:
        if allow_dot:
            return ""
        raise UpstreamImportError(
            ImportErrorCode.PATH_UNSAFE,
            f"Invalid empty relative path in Harbor archive: {raw_path!r}.",
            "Provide a clean relative POSIX file path.",
        )
    return "/".join(cleaned_segments)


def _read_bounded_stream(
    stream: Any,
    *,
    member_name: str,
    max_file_bytes: int,
    remaining_total: int,
    max_total_bytes: int,
) -> bytes:
    chunks: list[bytes] = []
    file_read = 0
    while True:
        chunk = stream.read(_READ_CHUNK_BYTES)
        if not chunk:
            break
        file_read += len(chunk)
        if file_read > max_file_bytes:
            raise UpstreamImportError(
                ImportErrorCode.SIZE_LIMIT,
                f"Harbor archive member {member_name!r} exceeds per-file limit ({max_file_bytes} bytes).",
                "Reduce the file size below 64 MiB or exclude large binary artifacts.",
            )
        if file_read > remaining_total:
            raise UpstreamImportError(
                ImportErrorCode.SIZE_LIMIT,
                f"Harbor archive exceeds total unpacked size limit ({max_total_bytes} bytes) while reading {member_name!r}.",
                "Split the upstream dataset or keep total unpacked size under 200 MiB.",
            )
        chunks.append(chunk)
    return b"".join(chunks)


def _decode_blob_bytes(blob: Any, *, max_total_bytes: int) -> bytes:
    if isinstance(blob, (bytes, bytearray)):
        data = bytes(blob)
    elif isinstance(blob, str):
        try:
            data = base64.b64decode(blob, validate=True)
        except (binascii.Error, ValueError):
            try:
                data = base64.b64decode(blob.strip(), validate=False)
            except (binascii.Error, ValueError) as exc:
                raise UpstreamImportError(
                    ImportErrorCode.FORMAT_UNRECOGNIZED,
                    f"Packed Harbor blob is not valid base64: {exc}",
                    "Provide raw bytes, base64-encoded tar/zip, or a file mapping.",
                ) from exc
    elif isinstance(blob, list):
        if len(blob) > max_total_bytes:
            raise UpstreamImportError(
                ImportErrorCode.SIZE_LIMIT,
                f"Packed Harbor byte list ({len(blob)} bytes) exceeds size limit ({max_total_bytes} bytes).",
                "Keep packed task archives under 200 MiB.",
            )
        try:
            data = bytes(blob)
        except (TypeError, ValueError) as exc:
            raise UpstreamImportError(
                ImportErrorCode.FORMAT_UNRECOGNIZED,
                f"Packed Harbor list blob is not a valid byte sequence: {exc}",
                "Provide a tar/zip archive or a {path: bytes} file dictionary.",
            ) from exc
    else:
        raise UpstreamImportError(
            ImportErrorCode.FORMAT_UNRECOGNIZED,
            f"Unsupported packed Harbor blob type: {type(blob).__name__}.",
            "Expected a tar/zip archive (bytes, base64 str, byte list) or a file mapping.",
        )

    if len(data) > max_total_bytes:
        raise UpstreamImportError(
            ImportErrorCode.SIZE_LIMIT,
            f"Packed Harbor archive ({len(data)} bytes) exceeds size limit ({max_total_bytes} bytes).",
            "Keep packed task archives under 200 MiB.",
        )
    return data


def _unpack_file_mapping(
    mapping: Mapping[str, Any],
    *,
    max_file_bytes: int,
    max_total_bytes: int,
    max_members: int,
) -> dict[str, bytes]:
    if len(mapping) > max_members:
        raise UpstreamImportError(
            ImportErrorCode.SIZE_LIMIT,
            f"Packed Harbor file dict ({len(mapping)} entries) exceeds member limit ({max_members}).",
            "Reduce the number of files in the task below 20,000.",
        )
    files: dict[str, bytes] = {}
    seen_lower: set[str] = set()
    total_bytes = 0
    for raw_name, raw_val in mapping.items():
        if not isinstance(raw_name, str):
            raise UpstreamImportError(
                ImportErrorCode.PATH_UNSAFE,
                f"Non-string file path key in packed Harbor mapping: {raw_name!r}.",
                "Use relative POSIX string paths as keys.",
            )
        rel = _validate_archive_path(raw_name)
        rel_lower = rel.lower()
        if rel_lower in seen_lower:
            raise UpstreamImportError(
                ImportErrorCode.PATH_UNSAFE,
                f"Duplicate or case-colliding member path in Harbor file mapping: {rel!r}.",
                "Remove duplicate or case-colliding entries from the upstream Harbor task.",
            )
        seen_lower.add(rel_lower)
        if isinstance(raw_val, (bytes, bytearray)):
            content = bytes(raw_val)
        elif isinstance(raw_val, str):
            content = raw_val.encode("utf-8")
        else:
            raise UpstreamImportError(
                ImportErrorCode.FORMAT_UNRECOGNIZED,
                f"Unsupported file content type for {rel!r}: {type(raw_val).__name__}.",
                "File mapping values must be bytes or UTF-8 strings.",
            )
        if len(content) > max_file_bytes:
            raise UpstreamImportError(
                ImportErrorCode.SIZE_LIMIT,
                f"File {rel!r} ({len(content)} bytes) exceeds per-file limit ({max_file_bytes} bytes).",
                "Keep individual files under 64 MiB.",
            )
        total_bytes += len(content)
        if total_bytes > max_total_bytes:
            raise UpstreamImportError(
                ImportErrorCode.SIZE_LIMIT,
                f"Packed Harbor task exceeds total size limit ({max_total_bytes} bytes).",
                "Keep total unpacked task size under 200 MiB.",
            )
        files[rel] = content
    return files


def unpack(
    blob: Any,
    *,
    max_file_bytes: int = MAX_FILE_BYTES,
    max_total_bytes: int = MAX_TOTAL_BYTES,
    max_members: int = MAX_MEMBERS,
) -> dict[str, bytes]:
    """Hardened Harbor task unpacker for tar/tar.gz/zip blobs or file dicts.

    Rejects symlinks, hardlinks, devices/FIFOs, ``..`` traversal, absolute paths,
    >64 MiB per file, >200 MiB total, >20k members, and tasks missing ``task.toml``.
    """
    if isinstance(blob, Mapping):
        files = _unpack_file_mapping(
            blob,
            max_file_bytes=max_file_bytes,
            max_total_bytes=max_total_bytes,
            max_members=max_members,
        )
    else:
        data = _decode_blob_bytes(blob, max_total_bytes=max_total_bytes)
        files = {}
        seen_lower: set[str] = set()
        total_bytes = 0
        if data[:2] == b"PK":
            try:
                with zipfile.ZipFile(io.BytesIO(data)) as zf:
                    infos = zf.infolist()
                    if len(infos) > max_members:
                        raise UpstreamImportError(
                            ImportErrorCode.SIZE_LIMIT,
                            f"Zip archive member count ({len(infos)}) exceeds limit ({max_members}).",
                            "Keep archive member count under 20,000.",
                        )
                    for info in infos:
                        mode = info.external_attr >> 16
                        if stat.S_ISLNK(mode):
                            raise UpstreamImportError(
                                ImportErrorCode.PATH_UNSAFE,
                                f"Symlink member not allowed in Harbor zip archive: {info.filename!r}.",
                                "Remove symlinks from the upstream Harbor task archive.",
                            )
                        if info.is_dir():
                            raw_dir = info.filename.rstrip("/")
                            if raw_dir:
                                _validate_archive_path(raw_dir, allow_dot=True)
                            continue
                        rel = _validate_archive_path(info.filename)
                        rel_lower = rel.lower()
                        if rel_lower in seen_lower:
                            raise UpstreamImportError(
                                ImportErrorCode.PATH_UNSAFE,
                                f"Duplicate or case-colliding member path in Harbor zip archive: {rel!r}.",
                                "Remove duplicate or case-colliding entries from the upstream Harbor task archive.",
                            )
                        seen_lower.add(rel_lower)
                        if info.file_size > max_file_bytes:
                            raise UpstreamImportError(
                                ImportErrorCode.SIZE_LIMIT,
                                f"Zip member {rel!r} ({info.file_size} bytes) exceeds per-file limit ({max_file_bytes} bytes).",
                                "Keep individual files under 64 MiB.",
                            )
                        with zf.open(info, "r") as stream:
                            content = _read_bounded_stream(
                                stream,
                                member_name=rel,
                                max_file_bytes=max_file_bytes,
                                remaining_total=max_total_bytes - total_bytes,
                                max_total_bytes=max_total_bytes,
                            )
                        total_bytes += len(content)
                        files[rel] = content
            except UpstreamImportError:
                raise
            except (zipfile.BadZipFile, OSError, EOFError, ValueError) as exc:
                raise UpstreamImportError(
                    ImportErrorCode.FORMAT_UNRECOGNIZED,
                    f"Could not unpack Harbor zip archive: {exc}",
                    "Ensure the packed row blob is a valid zip or tar archive.",
                ) from exc
        else:
            try:
                with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as tf:
                    member_count = 0
                    for member in tf:
                        member_count += 1
                        if member_count > max_members:
                            raise UpstreamImportError(
                                ImportErrorCode.SIZE_LIMIT,
                                f"Tar archive exceeds member count limit ({max_members}).",
                                "Keep archive member count under 20,000.",
                            )
                        if member.issym() or member.islnk():
                            raise UpstreamImportError(
                                ImportErrorCode.PATH_UNSAFE,
                                f"Symlink or hardlink not allowed in Harbor tar archive: {member.name!r}.",
                                "Remove symlinks and hardlinks from the upstream Harbor task archive.",
                            )
                        if (
                            member.isdev()
                            or member.ischr()
                            or member.isblk()
                            or member.isfifo()
                        ):
                            raise UpstreamImportError(
                                ImportErrorCode.PATH_UNSAFE,
                                f"Special device/FIFO member not allowed in Harbor tar archive: {member.name!r}.",
                                "Include only regular files and directories in the task archive.",
                            )
                        if member.isdir():
                            raw_dir = member.name.rstrip("/")
                            if raw_dir:
                                _validate_archive_path(raw_dir, allow_dot=True)
                            continue
                        if not member.isreg():
                            raise UpstreamImportError(
                                ImportErrorCode.PATH_UNSAFE,
                                f"Unsupported non-regular tar member: {member.name!r}.",
                                "Include only regular files in the Harbor task archive.",
                            )
                        rel = _validate_archive_path(member.name)
                        rel_lower = rel.lower()
                        if rel_lower in seen_lower:
                            raise UpstreamImportError(
                                ImportErrorCode.PATH_UNSAFE,
                                f"Duplicate or case-colliding member path in Harbor tar archive: {rel!r}.",
                                "Remove duplicate or case-colliding entries from the upstream Harbor task archive.",
                            )
                        seen_lower.add(rel_lower)
                        if member.size < 0 or member.size > max_file_bytes:
                            raise UpstreamImportError(
                                ImportErrorCode.SIZE_LIMIT,
                                f"Tar member {rel!r} ({member.size} bytes) exceeds per-file limit ({max_file_bytes} bytes).",
                                "Keep individual files under 64 MiB.",
                            )
                        extracted = tf.extractfile(member)
                        if extracted is None:
                            raise UpstreamImportError(
                                ImportErrorCode.FORMAT_UNRECOGNIZED,
                                f"Failed to read tar member {rel!r}.",
                                "Verify the upstream tar archive is not corrupted.",
                            )
                        with extracted:
                            content = _read_bounded_stream(
                                extracted,
                                member_name=rel,
                                max_file_bytes=max_file_bytes,
                                remaining_total=max_total_bytes - total_bytes,
                                max_total_bytes=max_total_bytes,
                            )
                        total_bytes += len(content)
                        files[rel] = content
            except UpstreamImportError:
                raise
            except (tarfile.TarError, OSError, EOFError, gzip.BadGzipFile, ValueError) as exc:
                raise UpstreamImportError(
                    ImportErrorCode.FORMAT_UNRECOGNIZED,
                    f"Could not unpack Harbor tar archive: {exc}",
                    "Ensure the packed row blob is a valid tar, tar.gz, or zip archive.",
                ) from exc

    # Strip an enclosing wrapper directory around the shallowest task.toml.
    tomls = [name for name in files if posixpath.basename(name) == "task.toml"]
    if not tomls:
        raise UpstreamImportError(
            ImportErrorCode.FORMAT_UNRECOGNIZED,
            "Packed Harbor task archive is missing required 'task.toml'.",
            "Every Harbor task must include a 'task.toml' at its task root.",
        )
    shallowest = min(tomls, key=lambda name: (name.count("/"), name))
    root = posixpath.dirname(shallowest)
    if root:
        prefix = root + "/"
        files = {
            name[len(prefix) :]: content
            for name, content in files.items()
            if name.startswith(prefix) and name[len(prefix) :]
        }
    if "task.toml" not in files:
        raise UpstreamImportError(
            ImportErrorCode.FORMAT_UNRECOGNIZED,
            "Packed Harbor task archive is missing required 'task.toml'.",
            "Every Harbor task must include a 'task.toml' at its task root.",
        )
    return files


# ---------------------------------------------------------------------------
# TOML masking & targeted editing
# ---------------------------------------------------------------------------


def _toml_value_end(lines: list[str], index: int, value: str) -> int:
    """Return the final line index of a TOML value starting on ``index``."""
    if not re.match(r"\s*(\[|\{|\"\"\"|''')", value):
        return index
    acc = value
    for j in range(index, min(len(lines), index + 5000)):
        if j > index:
            acc += "\n" + lines[j]
        if re.search(r"(\]|\}|\"\"\"|''')\s*(#.*)?$", lines[j] if j > index else value):
            try:
                tomllib.loads("x = " + acc)
                return j
            except tomllib.TOMLDecodeError:
                pass
    return index


def _masked_toml(text: str) -> str:
    """Mask answer-like keys and tables in ``task.toml`` (ported from fineenvs catalog)."""
    lines = text.splitlines()
    out: list[str] = []
    hidden = False
    in_metadata = False
    i = 0
    while i < len(lines):
        line = lines[i]
        key_match = _TOML_KEY_RE.match(line)
        table_match = None if key_match else _TOML_TABLE_RE.match(line)
        if table_match:
            table_name = table_match.group(1).strip()
            hidden = bool(ANSWER_KEY.search(table_name)) and not re.fullmatch(
                r"solution(\.env)?", table_name
            )
            in_metadata = table_name == "metadata" or table_name.startswith("metadata.")
            out.append(line)
            i += 1
            continue
        if key_match:
            end = _toml_value_end(lines, i, key_match.group(4))
            raw_key = key_match.group(2).strip().strip("\"'")
            leaf_key = raw_key.rsplit(".", 1)[-1].lower()
            is_sensitive = (
                hidden
                or bool(ANSWER_KEY.search(raw_key))
                or (in_metadata and leaf_key in _EXTRA_META_SECRET_KEYS)
            )
            if is_sensitive:
                out.append(f'{key_match.group(1)}{key_match.group(2)}{key_match.group(3)}"<withheld>"')
            else:
                out.extend(lines[i : end + 1])
            i = end + 1
            continue
        out.append(line)
        i += 1
    result = "\n".join(out)
    return result + ("\n" if text.endswith("\n") or result else "")


def _upsert_toml_table_string(
    toml_text: str,
    *,
    table: str,
    key: str,
    value: str,
) -> str:
    """Set ``[table].key = "<value>"`` in TOML text, preserving other keys/comments."""
    encoded = json.dumps(value)
    lines = toml_text.splitlines()
    out: list[str] = []
    current_table = ""
    table_seen = False
    replaced = False
    dotted_key = f"{table}.{key}"

    i = 0
    while i < len(lines):
        line = lines[i]
        key_match = _TOML_KEY_RE.match(line)
        table_match = None if key_match else _TOML_TABLE_RE.match(line)
        if table_match:
            if current_table == table and not replaced:
                out.append(f"{key} = {encoded}")
                replaced = True
            current_table = table_match.group(1).strip()
            if current_table == table:
                table_seen = True
            out.append(line)
            i += 1
            continue
        if key_match:
            end = _toml_value_end(lines, i, key_match.group(4))
            raw_key = key_match.group(2).strip().strip("\"'")
            if (current_table == table and raw_key == key) or (
                not current_table and raw_key == dotted_key
            ):
                out.append(f"{key_match.group(1)}{key_match.group(2)}{key_match.group(3)}{encoded}")
                replaced = True
            else:
                out.extend(lines[i : end + 1])
            i = end + 1
            continue
        out.append(line)
        i += 1

    if not replaced:
        if table_seen and current_table == table:
            out.append(f"{key} = {encoded}")
        elif not table_seen:
            if out and out[-1].strip():
                out.append("")
            out.append(f"[{table}]")
            out.append(f"{key} = {encoded}")

    return "\n".join(out) + "\n"


# ---------------------------------------------------------------------------
# Immutable OCI image pinning & registry mirror rewrite
# ---------------------------------------------------------------------------


def _strip_image_tag(repo_with_optional_tag: str) -> str:
    last_slash = repo_with_optional_tag.rfind("/")
    last_colon = repo_with_optional_tag.rfind(":")
    if last_colon > last_slash:
        return repo_with_optional_tag[:last_colon]
    return repo_with_optional_tag


def _apply_registry_mirror(repo: str, mirror: str) -> str:
    clean_mirror = mirror.strip().rstrip("/").lower()
    if not clean_mirror:
        return repo
    if repo == clean_mirror or repo.startswith(clean_mirror + "/"):
        return repo
    return f"{clean_mirror}/{repo}"


def _resolve_pinned_image(
    raw_image: str,
    *,
    ref: UpstreamRef,
    task_id: str,
    source_label: str,
    mirror: str,
    fetcher: Fetcher | None = None,
) -> tuple[str, str, str]:
    """Resolve an OCI image reference to ``(pinned_ref, repo_key, digest)`` or fail closed."""
    cleaned = raw_image.strip()
    if not cleaned:
        raise UpstreamImportError(
            ImportErrorCode.DIGEST_REQUIRED,
            f"Empty container image reference in task {task_id!r} ({source_label}).",
            "Pin every container image with an explicit '@sha256:<64hex>' digest.",
        )

    digest: str | None = None
    repo_no_tag: str
    if "@" in cleaned:
        repo_part, digest_part = cleaned.split("@", 1)
        if not OCI_DIGEST_RE.fullmatch(digest_part):
            raise UpstreamImportError(
                ImportErrorCode.DIGEST_REQUIRED,
                f"Container image {cleaned!r} in task {task_id!r} ({source_label}) has invalid digest {digest_part!r}.",
                "Use an immutable '@sha256:<64 lowercase hex>' digest.",
            )
        repo_no_tag = _strip_image_tag(repo_part).lower()
        digest = digest_part
    else:
        stripped = _strip_image_tag(cleaned)
        digest = (
            ref.oci_digests.get(cleaned)
            or ref.oci_digests.get(stripped)
            or ref.oci_digests.get(cleaned.lower())
            or ref.oci_digests.get(stripped.lower())
        )
        if digest is None:
            resolver = getattr(fetcher, "resolve_oci_digest", None)
            if callable(resolver):
                try:
                    resolved = resolver(cleaned, mirror=mirror)
                except (UpstreamImportError, ValueError, OSError) as exc:
                    raise UpstreamImportError(
                        ImportErrorCode.DIGEST_REQUIRED,
                        f"Unpinned container image {cleaned!r} in task {task_id!r} ({source_label}) could not be resolved to an immutable '@sha256:<64hex>' digest: {exc}",
                        "Pin the image in task.toml/Dockerfile or supply its digest via UpstreamRef.oci_digests.",
                    ) from exc
                if isinstance(resolved, str) and OCI_DIGEST_RE.fullmatch(resolved.strip()):
                    digest = resolved.strip()
        if digest is None:
            raise UpstreamImportError(
                ImportErrorCode.DIGEST_REQUIRED,
                f"Unpinned container image {cleaned!r} in task {task_id!r} ({source_label}) lacks an immutable '@sha256:<64hex>' digest.",
                "Pin the image in task.toml/Dockerfile or supply its digest via UpstreamRef.oci_digests.",
            )
        repo_no_tag = stripped.lower()

    effective_repo = _apply_registry_mirror(repo_no_tag, mirror)
    pinned_ref = f"{effective_repo}@{digest}"
    if not is_pinned_image_ref(pinned_ref):
        raise UpstreamImportError(
            ImportErrorCode.DIGEST_REQUIRED,
            f"Normalized container image reference {pinned_ref!r} in task {task_id!r} ({source_label}) is invalid.",
            "Use a valid lowercase OCI repository name pinned with '@sha256:<64hex>'.",
        )
    return pinned_ref, effective_repo, digest


def _record_oci_digest(
    recorded: dict[str, str],
    repo_key: str,
    digest: str,
) -> None:
    existing = recorded.get(repo_key)
    if existing is None or existing == digest:
        recorded[repo_key] = digest
        return
    # Disambiguate rare case where the same repo is pinned to two different digests across tasks.
    recorded[f"{repo_key}:{digest[7:19]}"] = digest


def _pin_dockerfile(
    dockerfile_text: str,
    *,
    ref: UpstreamRef,
    task_id: str,
    source_label: str,
    mirror: str,
    recorded_digests: dict[str, str],
    fetcher: Fetcher | None = None,
) -> str:
    """Validate and pin every external ``FROM``, ``COPY --from=``, and ``RUN --mount=...,from=`` image."""
    lines = dockerfile_text.splitlines()
    out: list[str] = []
    stages: set[str] = set()
    current_cmd: str | None = None

    def _replace_copy_from(m: re.Match[str]) -> str:
        image = m.group("image").strip()
        if image.lower() in stages or image.isdigit():
            return m.group(0)
        pinned_ref, repo_key, digest = _resolve_pinned_image(
            image,
            ref=ref,
            task_id=task_id,
            source_label=f"{source_label} (COPY --from)",
            mirror=mirror,
            fetcher=fetcher,
        )
        _record_oci_digest(recorded_digests, repo_key, digest)
        quote = m.group("quote")
        return f"{m.group('prefix')}{quote}{pinned_ref}{quote}"

    def _replace_mount_from(m: re.Match[str]) -> str:
        image = m.group("image").strip()
        if image.lower() in stages:
            return m.group(0)
        pinned_ref, repo_key, digest = _resolve_pinned_image(
            image,
            ref=ref,
            task_id=task_id,
            source_label=f"{source_label} (RUN --mount from)",
            mirror=mirror,
            fetcher=fetcher,
        )
        _record_oci_digest(recorded_digests, repo_key, digest)
        quote = m.group("quote")
        return f"{m.group('sep')}{m.group('key')}{quote}{pinned_ref}{quote}"

    def _replace_run_mount(m: re.Match[str]) -> str:
        spec = _MOUNT_FROM_KV_RE.sub(_replace_mount_from, m.group("spec"))
        return f"{m.group('prefix')}{spec}"

    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            out.append(line)
            continue

        if current_cmd is None:
            instr_match = _DOCKER_INSTR_RE.match(line)
            cmd = instr_match.group("cmd").upper() if instr_match else ""
        else:
            cmd = current_cmd

        rewritten = line
        if cmd == "FROM" and current_cmd is None:
            match = _FROM_LINE_RE.match(line)
            if match is not None:
                image = match.group("image").strip()
                suffix = match.group("suffix")
                stage_match = _AS_STAGE_RE.search(suffix)
                if image.lower() != "scratch" and image.lower() not in stages:
                    pinned_ref, repo_key, digest = _resolve_pinned_image(
                        image,
                        ref=ref,
                        task_id=task_id,
                        source_label=source_label,
                        mirror=mirror,
                        fetcher=fetcher,
                    )
                    _record_oci_digest(recorded_digests, repo_key, digest)
                    rewritten = f"{match.group('prefix')}{pinned_ref}{suffix}"
                if stage_match is not None:
                    stages.add(stage_match.group("stage").lower())
        elif cmd == "COPY":
            rewritten = _COPY_FROM_FLAG_RE.sub(_replace_copy_from, line)
        elif cmd == "RUN":
            rewritten = _RUN_MOUNT_FLAG_RE.sub(_replace_run_mount, line)

        out.append(rewritten)
        current_cmd = cmd if line.rstrip().endswith("\\") else None

    result = "\n".join(out)
    return result + ("\n" if dockerfile_text.endswith("\n") or result else "")


def _iter_compose_services(doc: Any) -> list[dict[str, Any]]:
    """Return mutable service mapping entries from a Docker Compose document."""
    if not isinstance(doc, dict):
        return []
    services = doc.get("services")
    if isinstance(services, dict):
        return [svc for svc in services.values() if isinstance(svc, dict)]
    # Compose v1 top-level services mapping fallback
    return [val for val in doc.values() if isinstance(val, dict) and "image" in val]


def _pin_compose_file(
    compose_text: str,
    *,
    ref: UpstreamRef,
    task_id: str,
    source_label: str,
    mirror: str,
    recorded_digests: dict[str, str],
    fetcher: Fetcher | None = None,
) -> str:
    """Validate and pin every ``image:`` entry in a Docker Compose YAML file."""
    try:
        doc = yaml.safe_load(compose_text)
    except yaml.YAMLError as exc:
        raise UpstreamImportError(
            ImportErrorCode.FORMAT_UNRECOGNIZED,
            f"Malformed compose YAML {source_label!r} in task {task_id!r}: {exc}",
            "Fix YAML syntax in the upstream compose file.",
        ) from exc

    resolved_by_raw: dict[str, str] = {}
    services = _iter_compose_services(doc)
    for svc in services:
        if "image" not in svc:
            continue
        raw_img = svc.get("image")
        if not isinstance(raw_img, str) or not raw_img.strip():
            raise UpstreamImportError(
                ImportErrorCode.DIGEST_REQUIRED,
                f"Compose file {source_label!r} in task {task_id!r} has empty or non-string 'image:' entry.",
                "Pin every compose service image with '@sha256:<64hex>'.",
            )
        pinned_ref, repo_key, digest = _resolve_pinned_image(
            raw_img,
            ref=ref,
            task_id=task_id,
            source_label=source_label,
            mirror=mirror,
            fetcher=fetcher,
        )
        _record_oci_digest(recorded_digests, repo_key, digest)
        resolved_by_raw[raw_img.strip()] = pinned_ref
        svc["image"] = pinned_ref

    if not resolved_by_raw:
        return compose_text

    # Prefer formatting-preserving line rewrite; verify with YAML re-parse and fall back to safe_dump.
    lines = compose_text.splitlines()
    out: list[str] = []
    for line in lines:
        match = _COMPOSE_IMAGE_LINE_RE.match(line)
        if match is not None:
            raw_img = match.group("image").strip()
            pinned = resolved_by_raw.get(raw_img)
            if pinned is not None:
                quote = match.group("quote")
                out.append(f"{match.group('prefix')}{quote}{pinned}{quote}{match.group('suffix')}")
                continue
        out.append(line)
    rewritten = "\n".join(out) + ("\n" if compose_text.endswith("\n") or out else "")

    try:
        reparsed = yaml.safe_load(rewritten)
    except yaml.YAMLError:
        reparsed = None

    all_pinned = reparsed is not None and all(
        isinstance(svc.get("image"), str) and is_pinned_image_ref(svc["image"])
        for svc in _iter_compose_services(reparsed)
        if "image" in svc
    )
    if all_pinned:
        return rewritten
    return yaml.safe_dump(doc, sort_keys=False)


# ---------------------------------------------------------------------------
# License normalization & tier classification
# ---------------------------------------------------------------------------


def _detect_spdx_from_license_text(text: str | None) -> str | None:
    if not text:
        return None
    head = text[:4096].lower()
    if "apache license" in head and "version 2.0" in head:
        return "Apache-2.0"
    if "permission is hereby granted, free of charge" in head and "mit license" in head:
        return "MIT"
    if "permission is hereby granted, free of charge" in head:
        return "MIT"
    if "creative commons attribution-noncommercial-sharealike 4.0" in head or "cc-by-nc-sa-4.0" in head:
        return "CC-BY-NC-SA-4.0"
    if "creative commons attribution-noncommercial 4.0" in head or "cc-by-nc-4.0" in head:
        return "CC-BY-NC-4.0"
    if "creative commons attribution-noderivatives 4.0" in head or "cc-by-nd-4.0" in head:
        return "CC-BY-ND-4.0"
    if "creative commons attribution-sharealike 4.0" in head or "cc-by-sa-4.0" in head:
        return "CC-BY-SA-4.0"
    if "creative commons attribution 4.0" in head or "cc-by-4.0" in head:
        return "CC-BY-4.0"
    if "cc0 1.0 universal" in head or "cc0-1.0" in head:
        return "CC0-1.0"
    if "redistribution and use in source and binary forms" in head:
        if "neither the name of" in head or "three-clause" in head:
            return "BSD-3-Clause"
        return "BSD-2-Clause"
    if "gnu general public license" in head:
        return "GPL-3.0-only"
    return None


def _resolve_license_and_tier(
    ref: UpstreamRef,
    probe: UpstreamProbe | None,
    repo_license_text: str | None,
    license_ack: str | None,
) -> tuple[str, StorageTier]:
    del ref
    raw_candidates: list[str | None] = []
    if probe is not None:
        raw_candidates.append(probe.card_license)
        for tag in probe.tags:
            if tag.lower().startswith("license:"):
                raw_candidates.append(tag)
    raw_candidates.append(_detect_spdx_from_license_text(repo_license_text))

    resolved_spdx: str | None = None
    for candidate in raw_candidates:
        if candidate is None:
            continue
        try:
            resolved_spdx = normalize_spdx(candidate)
            break
        except UpstreamImportError as exc:
            if exc.code is ImportErrorCode.LICENSE_UNKNOWN:
                continue
            raise

    if resolved_spdx is None:
        resolved_spdx = normalize_spdx(None)

    featured_tags = {"featured", "futureagi:featured", "tier:1"}
    is_featured = probe is not None and any(
        tag.lower() in featured_tags for tag in probe.tags
    )
    tier, _decision = classify_tier(
        resolved_spdx,
        (resolved_spdx,),
        featured=is_featured,
        gated=bool(probe and probe.gated),
        private=bool(probe and probe.private),
    )
    require_byo_license_ack(tier, resolved_spdx, license_ack)
    return resolved_spdx, tier


# ---------------------------------------------------------------------------
# Deterministic splits (C7)
# ---------------------------------------------------------------------------


def _normalize_split_name(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip().lower()
    if cleaned == "train":
        return "train"
    if cleaned == "test":
        return "test"
    if cleaned in ("validation", "val", "dev"):
        return "validation"
    return None


def _deterministic_split_for(task_id: str) -> str:
    return "test" if (hashlib.sha256(task_id.encode("utf-8")).digest()[0] % 10) < 1 else "train"


def _assign_splits(
    tasks: Sequence[_RawHarborTask],
    *,
    preserve_row_splits: bool,
) -> dict[str, str]:
    """Preserve explicit split metadata when present; else deterministic C7 hash split."""
    assigned: dict[str, str] = {}
    implicit_ids: list[str] = []

    for task in tasks:
        explicit = task.explicit_split
        if explicit is None and preserve_row_splits:
            explicit = task.row_split
        if explicit is not None:
            assigned[task.task_id] = explicit
        else:
            assigned[task.task_id] = _deterministic_split_for(task.task_id)
            implicit_ids.append(task.task_id)

    # When deterministic hashing was used across >=2 tasks, guarantee >=1 train and >=1 test.
    if implicit_ids and len(tasks) >= 2:
        train_ids = [tid for tid, split in assigned.items() if split == "train"]
        test_ids = [tid for tid, split in assigned.items() if split == "test"]
        if not test_ids:
            pick = min(
                implicit_ids,
                key=lambda tid: (hashlib.sha256(tid.encode("utf-8")).digest(), tid),
            )
            assigned[pick] = "test"
        elif not train_ids:
            pick = max(
                implicit_ids,
                key=lambda tid: (hashlib.sha256(tid.encode("utf-8")).digest(), tid),
            )
            assigned[pick] = "train"
    elif implicit_ids and len(tasks) == 1:
        # Single unlabelled task defaults to train so preview & C7/C8 work cleanly.
        assigned[implicit_ids[0]] = "train"

    return assigned


# ---------------------------------------------------------------------------
# Upstream file-tree & packed-row discovery
# ---------------------------------------------------------------------------


def _is_skipped_repo_path(rel_path: str) -> bool:
    parts = PurePosixPath(rel_path).parts
    if any(part in _SKIPPED_REPO_DIRS for part in parts[:-1]):
        return True
    name = parts[-1]
    return name in _SKIPPED_REPO_FILES or name.endswith(_SKIPPED_REPO_SUFFIXES)


def _sanitize_task_id(raw_id: str, used: set[str], fallback_index: int) -> str:
    candidate = raw_id.strip().strip("/")
    if "/" in candidate:
        candidate = candidate.rsplit("/", 1)[-1]
    candidate = _TASK_ID_CLEAN_RE.sub("-", candidate).strip("-.")
    if not candidate or candidate in (".", ".."):
        candidate = f"task-{fallback_index:04d}"
    if candidate not in used:
        used.add(candidate)
        return candidate
    suffix = hashlib.sha256(f"{raw_id}:{fallback_index}".encode("utf-8")).hexdigest()[:8]
    deduped = f"{candidate}-{suffix}"
    used.add(deduped)
    return deduped


def _find_file_tree_task_roots(file_paths: Sequence[str], subpath: str) -> list[str]:
    prefix = f"{subpath}/" if subpath else ""
    scoped = [
        path for path in file_paths if not prefix or path.startswith(prefix)
    ]
    toml_dirs: list[str] = []
    for path in sorted(scoped):
        if _is_skipped_repo_path(path):
            continue
        if posixpath.basename(path) == "task.toml":
            parent = posixpath.dirname(path)
            if parent:
                toml_dirs.append(parent)
    # Keep shallowest task roots so nested environment/task.toml files aren't double-counted.
    toml_dirs.sort(key=lambda d: (d.count("/"), d))
    roots: list[str] = []
    for candidate in toml_dirs:
        if any(candidate.startswith(existing + "/") for existing in roots):
            continue
        roots.append(candidate)
    return sorted(roots)


def _read_optional_repo_text(
    ref: UpstreamRef,
    fetcher: Fetcher,
    available_paths: Mapping[str, int],
    candidates: Sequence[str],
    *,
    subpath: str,
) -> str | None:
    search_paths: list[str] = []
    if subpath:
        search_paths.extend(f"{subpath}/{name}" for name in candidates)
    search_paths.extend(candidates)

    lower_map = {path.lower(): path for path in available_paths}
    for cand in search_paths:
        actual = available_paths.get(cand)
        resolved_path = cand if actual is not None else lower_map.get(cand.lower())
        if resolved_path is None:
            continue
        size = available_paths[resolved_path]
        if size > MAX_FILE_BYTES:
            continue
        try:
            raw = fetcher.read_bytes(ref, resolved_path, max_bytes=MAX_FILE_BYTES)
            return raw.decode("utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            continue
    return None


def _load_file_tree_tasks(
    ref: UpstreamRef,
    fetcher: Fetcher,
    file_entries: Sequence[tuple[str, int]],
    task_roots: Sequence[str],
) -> tuple[list[_RawHarborTask], bool]:
    available_sizes = dict(file_entries)
    truncated = len(task_roots) > MAX_IMPORT_TASKS
    selected_roots = list(task_roots[:MAX_IMPORT_TASKS])

    # Check if an upstream splits.json sits next to the task directories.
    upstream_splits: dict[str, str] = {}
    parent_dirs = {posixpath.dirname(root) for root in selected_roots}
    for parent in sorted(parent_dirs):
        splits_rel = f"{parent}/splits.json" if parent else "splits.json"
        if splits_rel in available_sizes and available_sizes[splits_rel] <= MAX_FILE_BYTES:
            try:
                raw_splits = json.loads(
                    fetcher.read_bytes(ref, splits_rel, max_bytes=MAX_FILE_BYTES).decode("utf-8")
                )
                if isinstance(raw_splits, Mapping):
                    mapping = raw_splits.get("splits", raw_splits)
                    if isinstance(mapping, Mapping):
                        for tid, sname in mapping.items():
                            norm = _normalize_split_name(sname)
                            if norm is not None:
                                upstream_splits[str(tid)] = norm
            except (ValueError, UnicodeDecodeError):
                pass

    total_members = 0
    total_bytes = 0
    used_ids: set[str] = set()
    tasks: list[_RawHarborTask] = []

    for idx, task_root in enumerate(selected_roots):
        prefix = task_root + "/"
        raw_id = posixpath.basename(task_root)
        task_id = _sanitize_task_id(raw_id, used_ids, idx)
        task_files: dict[str, bytes] = {}
        seen_lower: set[str] = set()
        for repo_path, reported_size in sorted(file_entries):
            if not repo_path.startswith(prefix):
                continue
            rel = repo_path[len(prefix) :]
            if not rel or _is_skipped_repo_path(rel):
                continue
            clean_rel = _validate_archive_path(rel)
            clean_lower = clean_rel.lower()
            if clean_lower in seen_lower:
                raise UpstreamImportError(
                    ImportErrorCode.PATH_UNSAFE,
                    f"Duplicate or case-colliding file path {clean_rel!r} in Harbor task {task_id!r}.",
                    "Remove duplicate or case-colliding files from the upstream Harbor task.",
                )
            seen_lower.add(clean_lower)
            total_members += 1
            if total_members > MAX_MEMBERS:
                raise UpstreamImportError(
                    ImportErrorCode.SIZE_LIMIT,
                    f"Upstream Harbor repository exceeds member limit ({MAX_MEMBERS} files).",
                    "Import a narrower subpath or keep total files under 20,000.",
                )
            if reported_size > MAX_FILE_BYTES:
                raise UpstreamImportError(
                    ImportErrorCode.SIZE_LIMIT,
                    f"File {repo_path!r} ({reported_size} bytes) exceeds per-file limit ({MAX_FILE_BYTES} bytes).",
                    "Keep individual files under 64 MiB.",
                )
            data = fetcher.read_bytes(ref, repo_path, max_bytes=MAX_FILE_BYTES)
            if len(data) > MAX_FILE_BYTES:
                raise UpstreamImportError(
                    ImportErrorCode.SIZE_LIMIT,
                    f"File {repo_path!r} ({len(data)} bytes) exceeds per-file limit ({MAX_FILE_BYTES} bytes).",
                    "Keep individual files under 64 MiB.",
                )
            total_bytes += len(data)
            if total_bytes > MAX_TOTAL_BYTES:
                raise UpstreamImportError(
                    ImportErrorCode.SIZE_LIMIT,
                    f"Total materialized size exceeds limit ({MAX_TOTAL_BYTES} bytes).",
                    "Import a narrower subpath or keep total unpacked size under 200 MiB.",
                )
            task_files[clean_rel] = data

        explicit_split = _extract_toml_split(task_files.get("task.toml")) or upstream_splits.get(raw_id)
        tasks.append(
            _RawHarborTask(
                task_id=task_id,
                files=task_files,
                explicit_split=explicit_split,
            )
        )
    return tasks, truncated


def _load_packed_row_tasks(
    ref: UpstreamRef,
    fetcher: Fetcher,
    probe: UpstreamProbe | None,
) -> tuple[list[_RawHarborTask], bool, bool]:
    probing_defaults = probe is None or not probe.split_counts
    if not probing_defaults:
        assert probe is not None
        splits_to_read = list(probe.split_counts.keys())
        split_budgets = allocate_split_budgets(probe.split_counts, max_tasks=MAX_IMPORT_TASKS)
    else:
        splits_to_read = list(_DEFAULT_ROW_SPLITS)
        split_budgets = {}

    total_members = 0
    total_bytes = 0
    used_ids: set[str] = set()
    tasks: list[_RawHarborTask] = []
    seen_valid_row_splits: set[str] = set()
    truncated = False

    for split_name in splits_to_read:
        remaining = MAX_IMPORT_TASKS - len(tasks)
        split_cap = min(remaining, split_budgets[split_name]) if split_name in split_budgets else remaining
        if split_cap <= 0:
            if not truncated:
                try:
                    if next(iter(fetcher.read_rows(ref, split_name, limit=1)), None) is not None:
                        truncated = True
                except (KeyError, LookupError, FileNotFoundError):
                    pass
                except UpstreamImportError as exc:
                    if not (is_split_not_found(exc) or (probing_defaults and exc.code is ImportErrorCode.UPSTREAM_GONE)):
                        raise
            continue

        try:
            row_iter = iter(fetcher.read_rows(ref, split_name, limit=split_cap + 1))
            rows: list[Mapping[str, Any]] = []
            for row in row_iter:
                if len(rows) >= split_cap:
                    truncated = True
                    break
                rows.append(row)
        except (KeyError, LookupError, FileNotFoundError):
            if not probing_defaults:
                raise
            continue
        except UpstreamImportError as exc:
            if is_split_not_found(exc):
                if not probing_defaults:
                    raise
                continue
            if exc.code is ImportErrorCode.UPSTREAM_GONE and probing_defaults:
                continue
            raise
        norm_split_name = _normalize_split_name(split_name)
        if rows and norm_split_name is not None:
            seen_valid_row_splits.add(norm_split_name)

        for row in rows:
            blob_col = next((col for col in row if col.lower() in BLOB_COLS), None)
            if blob_col is None or row.get(blob_col) is None:
                raise UpstreamImportError(
                    ImportErrorCode.FORMAT_UNRECOGNIZED,
                    f"Packed Harbor row in split {split_name!r} has no recognized archive column ({', '.join(BLOB_COLS)}).",
                    "Verify the dataset matches the packed Harbor format.",
                )
            remaining_bytes = MAX_TOTAL_BYTES - total_bytes
            remaining_members = MAX_MEMBERS - total_members
            if remaining_bytes <= 0 or remaining_members <= 0:
                raise UpstreamImportError(
                    ImportErrorCode.SIZE_LIMIT,
                    "Packed Harbor dataset exceeds total unpacked size or member limits.",
                    "Import a smaller split or subset of tasks.",
                )
            unpacked = unpack(
                row[blob_col],
                max_file_bytes=MAX_FILE_BYTES,
                max_total_bytes=remaining_bytes,
                max_members=remaining_members,
            )
            total_members += len(unpacked)
            total_bytes += sum(len(content) for content in unpacked.values())

            raw_ident = next(
                (str(row[col]) for col in _ROW_ID_COLS if row.get(col) is not None and str(row[col]).strip()),
                "",
            )
            if not raw_ident:
                raw_ident = _extract_toml_task_name(unpacked.get("task.toml")) or ""
            task_id = _sanitize_task_id(raw_ident, used_ids, len(tasks))

            explicit_split = _extract_toml_split(unpacked.get("task.toml")) or _normalize_split_name(
                row.get("split")
            )
            tasks.append(
                _RawHarborTask(
                    task_id=task_id,
                    files=unpacked,
                    explicit_split=explicit_split,
                    row_split=norm_split_name,
                )
            )

    preserve_row_splits = len(seen_valid_row_splits) >= 2
    return tasks, preserve_row_splits, truncated


def _extract_toml_split(toml_bytes: bytes | None) -> str | None:
    if toml_bytes is None:
        return None
    try:
        doc = tomllib.loads(toml_bytes.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError):
        return None
    meta = doc.get("metadata")
    if isinstance(meta, Mapping):
        return _normalize_split_name(meta.get("split"))
    return None


def _extract_toml_task_name(toml_bytes: bytes | None) -> str | None:
    if toml_bytes is None:
        return None
    try:
        doc = tomllib.loads(toml_bytes.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError):
        return None
    task_sec = doc.get("task")
    if isinstance(task_sec, Mapping):
        raw = task_sec.get("name")
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    return None


# ---------------------------------------------------------------------------
# Certifiability, manifest, NOTICE, and upstream.lock.json sidecar
# ---------------------------------------------------------------------------


def _evaluate_certifiable(
    tasks: Sequence[_MaterializedTask],
) -> tuple[bool, tuple[str, ...]]:
    """Return ``(certifiable, notes)`` matching ``certify.py`` Harbor requirements."""
    missing_solution: list[str] = []
    missing_tests: list[str] = []
    missing_instruction: list[str] = []

    for task in tasks:
        has_solution = any(
            f"solution/{cand}" in task.files and bool(task.files[f"solution/{cand}"].strip())
            for cand in _HARBOR_SOLUTION_CANDIDATES
        )
        if not has_solution:
            missing_solution.append(task.task_id)

        has_tests = any(
            marker in task.files and bool(task.files[marker].strip())
            for marker in _HARBOR_TEST_MARKERS
        )
        if not has_tests:
            missing_tests.append(task.task_id)

        has_instruction = any(
            name in task.files and bool(task.files[name].strip())
            for name in ("instruction.md", "prompt.txt")
        )
        if not has_instruction:
            missing_instruction.append(task.task_id)

    notes: list[str] = []
    if missing_solution:
        sample = ", ".join(missing_solution[:5])
        suffix = f" (+{len(missing_solution) - 5} more)" if len(missing_solution) > 5 else ""
        notes.append(
            f"Not certifiable: {len(missing_solution)} task(s) lack a valid solution/ script "
            f"({', '.join(_HARBOR_SOLUTION_SCRIPTS)}): {sample}{suffix}."
        )
    if missing_tests:
        sample = ", ".join(missing_tests[:5])
        suffix = f" (+{len(missing_tests) - 5} more)" if len(missing_tests) > 5 else ""
        notes.append(
            f"Not certifiable: {len(missing_tests)} task(s) lack valid tests/ verifier files: {sample}{suffix}."
        )
    if missing_instruction:
        sample = ", ".join(missing_instruction[:5])
        suffix = f" (+{len(missing_instruction) - 5} more)" if len(missing_instruction) > 5 else ""
        notes.append(
            f"Not certifiable: {len(missing_instruction)} task(s) lack instruction.md/prompt.txt: {sample}{suffix}."
        )

    return (not missing_solution and not missing_tests and not missing_instruction), tuple(notes)


def _make_package_name(ref: UpstreamRef) -> str:
    raw_parts = f"{ref.repo}-{ref.subpath}" if ref.subpath else ref.repo
    slug = _SLUG_STRIP_RE.sub("-", raw_parts.lower()).strip("-")
    if not slug:
        slug = "env"
    prefix = "harbor-"
    pkg_name = f"{prefix}{slug}"
    if len(pkg_name) > 40:
        digest = hashlib.sha256(ref.canonical_ref.encode("utf-8")).hexdigest()[:6]
        max_slug = 40 - len(prefix) - 1 - len(digest)
        trimmed = slug[:max_slug].rstrip("-") or "env"
        pkg_name = f"{prefix}{trimmed}-{digest}"
    env_refs.validate_name(pkg_name)
    return f"@upstream/{pkg_name}"


def _clean_plain_text(text: str, *, max_len: int, strip_angles: bool = False) -> str:
    cleaned = _CONTROL_CHAR_RE.sub(" ", text)
    if strip_angles:
        cleaned = cleaned.replace("<", "").replace(">", "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if len(cleaned) > max_len:
        cleaned = cleaned[: max_len - 1].rstrip() + "…"
    return cleaned


def _render_manifest_toml(
    *,
    ref: UpstreamRef,
    spdx: str,
    split_counts: Mapping[str, int],
    task_count: int,
    withheld_globs: Sequence[str],
    probe: UpstreamProbe | None,
) -> str:
    pkg_name = _make_package_name(ref)
    owner = ref.repo.split("/", 1)[0]
    title_raw = f"Harbor: {ref.repo}" + (f" ({ref.subpath})" if ref.subpath else "")
    title = _clean_plain_text(title_raw, max_len=120, strip_angles=True) or "Harbor Environment"

    excerpt = probe.readme_excerpt.strip() if probe is not None else ""
    summary_raw = (
        excerpt
        if excerpt
        else f"Imported Harbor benchmark from {ref.repo} ({task_count} task(s))."
    )
    summary = _clean_plain_text(summary_raw, max_len=280) or f"Imported Harbor benchmark from {ref.repo}."

    attribution = _clean_plain_text(
        f"Upstream dataset {ref.repo} at revision {ref.revision}",
        max_len=500,
    )
    withheld_toml = json.dumps(list(withheld_globs))

    lines = [
        f"schema = {json.dumps(env_manifest.MANIFEST_SCHEMA_ID)}",
        f"api = {json.dumps(env_manifest.MANIFEST_API_VERSION)}",
        f"name = {json.dumps(pkg_name)}",
        'version = "1.0.0"',
        'kind = "harbor"',
        f"title = {json.dumps(title)}",
        f"summary = {json.dumps(summary)}",
        'domain = "terminal_ops"',
        'modalities = ["shell", "text"]',
        f"withheld = {withheld_toml}",
        'answer_exposure = "public_upstream"',
        "",
        "[license]",
        f"package = {json.dumps(spdx)}",
        f"holder = {json.dumps(owner)}",
        f"source_url = {json.dumps(ref.upstream_url)}",
        'notice = "NOTICE"',
        "",
        "[[license.data]]",
        f"spdx = {json.dumps(spdx)}",
        f"holder = {json.dumps(owner)}",
        f"source_url = {json.dumps(ref.upstream_url)}",
        f"attribution = {json.dumps(attribution)}",
        "",
        "[harbor]",
        'root = "tasks"',
        "",
        "[splits]",
        f"train = {int(split_counts.get('train', 0))}",
        f"test = {int(split_counts.get('test', 0))}",
    ]
    val_count = int(split_counts.get("validation", 0))
    if val_count > 0:
        lines.append(f"validation = {val_count}")
    lines.extend(
        [
            "",
            "[limits]",
            "max_turns = 20",
            "call_timeout_seconds = 30",
            "memory_mb = 1024",
            "",
        ]
    )
    return "\n".join(lines)


def _render_notice(
    *,
    ref: UpstreamRef,
    spdx: str,
    upstream_notice: str | None,
) -> str:
    owner = ref.repo.split("/", 1)[0]
    header = (
        f"Imported Harbor Environment: {ref.repo}\n"
        f"Upstream Revision: {ref.revision}\n"
        f"Upstream URL: {ref.upstream_url}\n"
        f"Copyright / Holder: {owner}\n"
        f"License: {spdx}\n"
    )
    if upstream_notice and upstream_notice.strip():
        return f"{header}\n--- Upstream NOTICE ---\n{upstream_notice.strip()}\n"
    return header


def _build_and_validate_pin(
    *,
    ref: UpstreamRef,
    oci_digests: Mapping[str, str],
    spdx: str,
    tier: StorageTier,
) -> dict[str, Any]:
    pin_payload: dict[str, Any] = {
        "schema": PIN_SCHEMA_ID,
        "ecosystem": Ecosystem.HARBOR.value,
        "source_kind": ref.source_kind.value,
        "repo": ref.repo,
        "revision": ref.revision,
        "subpath": ref.subpath,
        "oci_digests": dict(sorted(oci_digests.items())),
        "upstream_url": ref.upstream_url,
        "license": {
            "spdx": spdx,
            "source_url": ref.upstream_url,
        },
        "tier": int(tier),
        "imported_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "alk_version": ALK_VERSION,
    }
    schema = json.loads(PIN_SCHEMA_PATH.read_text(encoding="utf-8"))
    try:
        jsonschema.validate(instance=pin_payload, schema=schema)
    except jsonschema.ValidationError as exc:
        raise UpstreamImportError(
            ImportErrorCode.INTEGRITY_MISMATCH,
            f"Generated {UPSTREAM_LOCK_FILENAME} failed schema validation: {exc.message}",
            "Check upstream reference fields and OCI digest formatting.",
        ) from exc
    return pin_payload


def _find_secret_fixture_file(raw_task: _RawHarborTask) -> str | None:
    """Return the first file path in ``raw_task`` matching envkit's secret content patterns."""
    for rel, content in sorted(raw_task.files.items()):
        if not content:
            continue
        name = PurePosixPath(rel).name
        if (
            name in env_files.SKIPPED_FILE_NAMES
            or name.endswith(env_files.SKIPPED_FILE_SUFFIXES)
            or name in env_files.STRIPPED_FILE_NAMES
            or secret_text(f"tasks/{raw_task.task_id}/{rel}")
        ):
            continue
        payload = (
            _masked_toml(content.decode("utf-8", errors="replace")).encode("utf-8")
            if rel == "task.toml"
            else content
        )
        if any(pattern.search(payload) for pattern in SECRET_CONTENT_PATTERNS):
            return rel
    return None


def _verify_no_withheld_leaks(selection: env_files.FileSelection) -> None:
    """Verify no Harbor withheld directory leaks into public/environment/preview sets."""
    for group_name, entries in (
        ("environment_files", selection.environment_files),
        ("public_suite_files", selection.public_suite_files),
        ("preview_files", selection.preview_files),
    ):
        for decision in entries:
            parts = PurePosixPath(decision.path).parts
            # Check directories beneath tasks/<task_id>/...
            if len(parts) >= 4 and parts[0] == "tasks":
                if parts[2].lower() in HARBOR_WITHHELD_DIRS:
                    raise UpstreamImportError(
                        ImportErrorCode.INTEGRITY_MISMATCH,
                        f"Withheld Harbor file {decision.path!r} leaked into {group_name}.",
                        "Ensure tests/, solution/, verifier/, and steps/ are withheld.",
                    )


def _write_and_validate_staged_package(
    dest: Path,
    *,
    manifest_toml: str,
    notice_text: str,
    pin_payload: Mapping[str, Any],
    tasks: Sequence[_MaterializedTask],
) -> env_manifest.EnvPackageManifest:
    dest.parent.mkdir(parents=True, exist_ok=True)
    stage_dir = Path(
        tempfile.mkdtemp(prefix=".harbor-import-stage-", dir=dest.parent)
    )
    try:
        (stage_dir / env_manifest.MANIFEST_FILENAME).write_text(
            manifest_toml, encoding="utf-8"
        )
        (stage_dir / "NOTICE").write_text(notice_text, encoding="utf-8")
        (stage_dir / UPSTREAM_LOCK_FILENAME).write_text(
            json.dumps(pin_payload, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        tasks_root = stage_dir / "tasks"
        tasks_root.mkdir(parents=True, exist_ok=True)
        for task in tasks:
            task_root = tasks_root / task.task_id
            for rel, content in sorted(task.files.items()):
                target = task_root / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(content)
                if rel.endswith(".sh") and (
                    rel.startswith("tests/") or rel.startswith("solution/")
                ):
                    os.chmod(target, 0o755)
                else:
                    os.chmod(target, 0o644)

        # Fail-closed validation in staging before committing to dest.
        try:
            staged_manifest = env_manifest.load_manifest(stage_dir)
        except Exception as exc:  # noqa: BLE001
            raise UpstreamImportError(
                ImportErrorCode.INTEGRITY_MISMATCH,
                f"Generated alk-env.toml failed manifest validation: {exc}",
                "Inspect upstream metadata and manifest generation rules.",
            ) from exc

        try:
            selection = env_files.select(stage_dir, staged_manifest)
        except env_files.SymlinkError as exc:
            raise UpstreamImportError(
                ImportErrorCode.PATH_UNSAFE,
                f"Symlink detected in materialized Harbor package: {exc}",
                "Remove symlinks from upstream Harbor assets.",
            ) from exc
        except env_files.FileSelectionError as exc:
            raise UpstreamImportError(
                ImportErrorCode.INTEGRITY_MISMATCH,
                f"Materialized Harbor package failed file selection: {exc}",
                "Remove secrets or invalid files from upstream Harbor assets.",
            ) from exc

        _verify_no_withheld_leaks(selection)

        if dest.exists():
            if not dest.is_dir():
                raise UpstreamImportError(
                    ImportErrorCode.PATH_UNSAFE,
                    f"Destination path {dest} exists and is not a directory.",
                    "Specify a directory path for materialization.",
                )
            for item in stage_dir.iterdir():
                target_item = dest / item.name
                if target_item.exists():
                    if target_item.is_dir():
                        shutil.rmtree(target_item)
                    else:
                        target_item.unlink()
                shutil.move(str(item), str(target_item))
            shutil.rmtree(stage_dir, ignore_errors=True)
        else:
            stage_dir.replace(dest)
    except BaseException:
        shutil.rmtree(stage_dir, ignore_errors=True)
        raise

    return env_manifest.load_manifest(dest)


# ---------------------------------------------------------------------------
# HarborImporter implementation
# ---------------------------------------------------------------------------


class HarborImporter:
    """Detector and materializer for Harbor directory repos and packed HF datasets."""

    ecosystem: ClassVar[Ecosystem] = Ecosystem.HARBOR

    def detect(self, probe: UpstreamProbe) -> float:
        """Score how strongly ``probe`` matches the Harbor ecosystem (0.0 .. 1.0)."""
        lowered_tags = {tag.strip().lower() for tag in probe.tags}
        if "library:harbor" in lowered_tags:
            return 0.95

        normalized_paths = [
            path.lstrip("./") for path in probe.file_paths if isinstance(path, str)
        ]
        if any(_HARBOR_TASKS_TOML_RE.match(path) for path in normalized_paths):
            return 0.95

        # Also recognize flat <task_id>/task.toml + <task_id>/instruction.md Harbor repos.
        toml_parents = {
            posixpath.dirname(path)
            for path in normalized_paths
            if posixpath.basename(path) == "task.toml" and posixpath.dirname(path)
        }
        if toml_parents and any(
            f"{parent}/instruction.md" in normalized_paths
            or f"{parent}/prompt.txt" in normalized_paths
            for parent in toml_parents
        ):
            return 0.95

        lowered_cols = {col.strip().lower() for col in probe.columns}
        if any(col in lowered_cols for col in BLOB_COLS):
            if lowered_cols & _TRACE_COLS:
                return 0.50
            return 0.90

        return 0.0

    def materialize(
        self,
        ref: UpstreamRef,
        dest: Path,
        *,
        fetcher: Fetcher,
        license_ack: str | None = None,
        probe: UpstreamProbe | None = None,
    ) -> ImportResult:
        """Materialize a pinned Harbor repository or packed dataset into ``dest``."""
        if ref.ecosystem is not Ecosystem.HARBOR:
            raise UpstreamImportError(
                ImportErrorCode.FORMAT_UNRECOGNIZED,
                f"HarborImporter cannot materialize ecosystem {ref.ecosystem.value!r}.",
                "Select the importer matching ref.ecosystem.",
            )

        sampled_tree = False
        try:
            raw_file_entries = list(fetcher.list_files(ref))
        except UpstreamImportError as exc:
            list_sample = getattr(fetcher, "list_files_sample", None)
            if exc.code is ImportErrorCode.SIZE_LIMIT and callable(list_sample):
                raw_file_entries = list(
                    list_sample(ref, max_items=_HARBOR_SAMPLE_MAX_ITEMS)
                )
                sampled_tree = True
            else:
                raise
        validated_file_entries: list[tuple[str, int]] = []
        for raw_path, size in raw_file_entries:
            clean_path = _validate_archive_path(raw_path)
            validated_file_entries.append((clean_path, int(size)))
        file_size_map = dict(validated_file_entries)

        repo_license_text = _read_optional_repo_text(
            ref, fetcher, file_size_map, _LICENSE_FILENAMES, subpath=ref.subpath
        )
        spdx, tier = _resolve_license_and_tier(ref, probe, repo_license_text, license_ack)
        upstream_notice = _read_optional_repo_text(
            ref, fetcher, file_size_map, _NOTICE_FILENAMES, subpath=ref.subpath
        )

        # Decide layout: file-tree Harbor repo vs packed-row Harbor dataset.
        task_roots = _find_file_tree_task_roots(
            [path for path, _ in validated_file_entries],
            ref.subpath,
        )
        if sampled_tree and task_roots:
            # Drop any trailing partial task directory truncated mid-task by sample_limit.
            all_paths = tuple(file_size_map.keys())
            task_roots = [
                root
                for root in task_roots
                if f"{root}/task.toml" in file_size_map
                and (
                    f"{root}/instruction.md" in file_size_map
                    or f"{root}/prompt.txt" in file_size_map
                )
                and any(p.startswith(f"{root}/tests/") for p in all_paths)
            ]
        if task_roots:
            raw_tasks, truncated = _load_file_tree_tasks(
                ref, fetcher, validated_file_entries, task_roots
            )
            preserve_row_splits = False
        else:
            raw_tasks, preserve_row_splits, truncated = _load_packed_row_tasks(
                ref, fetcher, probe
            )

        if not raw_tasks:
            raise UpstreamImportError(
                ImportErrorCode.FORMAT_UNRECOGNIZED,
                f"No Harbor tasks discovered in upstream repository {ref.repo!r}.",
                "Ensure the repository contains 'tasks/<id>/task.toml' or packed Harbor archive rows.",
            )

        # Quarantine individual leaky tasks (environment/<withheld_dir>/) on multi-task repos,
        # while keeping fail-closed PATH_UNSAFE when 1 task or all tasks are leaky.
        quarantine_notes: list[str] = []
        clean_raw_tasks: list[_RawHarborTask] = []
        first_leaky_error: UpstreamImportError | None = None
        for raw_task in raw_tasks:
            leaky_rel: str | None = None
            for rel in sorted(raw_task.files):
                parts = PurePosixPath(rel).parts
                if (
                    len(parts) >= 2
                    and parts[0].lower() == "environment"
                    and parts[1].lower() in HARBOR_WITHHELD_DIRS
                ):
                    leaky_rel = rel
                    break
            if leaky_rel is not None:
                err = UpstreamImportError(
                    ImportErrorCode.PATH_UNSAFE,
                    f"Withheld directory path {leaky_rel!r} is not allowed under environment/ in task {raw_task.task_id!r}.",
                    "Place tests/, solution/, verifier/, and steps/ at the task root, not under environment/.",
                )
                if len(raw_tasks) == 1:
                    raise err
                if first_leaky_error is None:
                    first_leaky_error = err
                quarantine_notes.append(
                    f"Skipped task {raw_task.task_id!r}: contains withheld directory under environment/ ({leaky_rel!r})."
                )
                continue
            clean_raw_tasks.append(raw_task)

        if not clean_raw_tasks:
            assert first_leaky_error is not None
            raise first_leaky_error

        # Quarantine individual tasks containing secret-like fixture patterns on multi-task repos,
        # while keeping 1-task and all-secret repos failing closed via env_files.select().
        if len(clean_raw_tasks) > 1:
            non_secret_tasks: list[_RawHarborTask] = []
            secret_notes: list[str] = []
            for raw_task in clean_raw_tasks:
                secret_rel = _find_secret_fixture_file(raw_task)
                if secret_rel is not None:
                    secret_notes.append(
                        f"Skipped task {raw_task.task_id!r}: contains secret-like fixture pattern in {secret_rel!r}."
                    )
                    continue
                non_secret_tasks.append(raw_task)
            if non_secret_tasks and secret_notes:
                clean_raw_tasks = non_secret_tasks
                quarantine_notes.extend(secret_notes)

        # Deterministic C7 splits computed over surviving clean tasks.
        split_map = _assign_splits(
            clean_raw_tasks, preserve_row_splits=preserve_row_splits
        )

        mirror = os.environ.get(ENV_HUB_REGISTRY_MIRROR_VAR, "").strip()
        recorded_digests: dict[str, str] = {}
        materialized_tasks: list[_MaterializedTask] = []
        has_steps_files = False

        for raw_task in clean_raw_tasks:
            task_id = raw_task.task_id
            assigned_split = split_map[task_id]
            task_files: dict[str, bytes] = {}

            raw_toml_bytes = raw_task.files.get("task.toml")
            if raw_toml_bytes is None:
                raise UpstreamImportError(
                    ImportErrorCode.FORMAT_UNRECOGNIZED,
                    f"Harbor task {task_id!r} is missing required 'task.toml'.",
                    "Every Harbor task must include a valid 'task.toml'.",
                )
            try:
                raw_toml_text = raw_toml_bytes.decode("utf-8")
                toml_doc = tomllib.loads(raw_toml_text)
            except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
                raise UpstreamImportError(
                    ImportErrorCode.FORMAT_UNRECOGNIZED,
                    f"Harbor task {task_id!r} has invalid task.toml: {exc}",
                    "Fix TOML syntax in the upstream task.toml.",
                ) from exc

            # Mask answer-like metadata fields in task.toml.
            cleaned_toml = _masked_toml(raw_toml_text)

            # Enforce immutable OCI pinning on [environment].docker_image.
            env_sec = toml_doc.get("environment")
            if isinstance(env_sec, Mapping) and env_sec.get("docker_image") is not None:
                raw_img = env_sec.get("docker_image")
                if not isinstance(raw_img, str):
                    raise UpstreamImportError(
                        ImportErrorCode.DIGEST_REQUIRED,
                        f"Harbor task {task_id!r} has non-string [environment].docker_image.",
                        "Specify a digest-pinned image string '<repo>@sha256:<64hex>'.",
                    )
                pinned_ref, repo_key, digest = _resolve_pinned_image(
                    raw_img,
                    ref=ref,
                    task_id=task_id,
                    source_label="task.toml [environment].docker_image",
                    mirror=mirror,
                    fetcher=fetcher,
                )
                _record_oci_digest(recorded_digests, repo_key, digest)
                if pinned_ref != raw_img.strip():
                    cleaned_toml = _upsert_toml_table_string(
                        cleaned_toml,
                        table="environment",
                        key="docker_image",
                        value=pinned_ref,
                    )

            # Persist resolved split into [metadata].split so C7 is self-consistent.
            cleaned_toml = _upsert_toml_table_string(
                cleaned_toml,
                table="metadata",
                key="split",
                value=assigned_split,
            )
            # Re-parse final task.toml to guarantee valid TOML.
            try:
                tomllib.loads(cleaned_toml)
            except tomllib.TOMLDecodeError as exc:
                raise UpstreamImportError(
                    ImportErrorCode.INTEGRITY_MISMATCH,
                    f"Sanitized task.toml for task {task_id!r} failed TOML validation: {exc}",
                    "Inspect the upstream task.toml structure.",
                ) from exc

            task_files["task.toml"] = cleaned_toml.encode("utf-8")

            for rel, content in sorted(raw_task.files.items()):
                if rel == "task.toml":
                    continue
                parts = PurePosixPath(rel).parts
                if parts and parts[0].lower() == "steps":
                    has_steps_files = True
                if len(parts) >= 2 and parts[0].lower() == "environment":
                    if parts[1].lower() in HARBOR_WITHHELD_DIRS:
                        raise UpstreamImportError(
                            ImportErrorCode.PATH_UNSAFE,
                            f"Withheld directory path {rel!r} is not allowed under environment/ in task {task_id!r}.",
                            "Place tests/, solution/, verifier/, and steps/ at the task root, not under environment/.",
                        )
                if parts and parts[0].lower() not in HARBOR_WITHHELD_DIRS:
                    basename_lower = parts[-1].lower()
                    if basename_lower.startswith(("dockerfile", "containerfile")):
                        pinned_df = _pin_dockerfile(
                            content.decode("utf-8", errors="replace"),
                            ref=ref,
                            task_id=task_id,
                            source_label=rel,
                            mirror=mirror,
                            recorded_digests=recorded_digests,
                            fetcher=fetcher,
                        )
                        content = pinned_df.encode("utf-8")
                    elif basename_lower in _COMPOSE_FILENAMES:
                        pinned_compose = _pin_compose_file(
                            content.decode("utf-8", errors="replace"),
                            ref=ref,
                            task_id=task_id,
                            source_label=rel,
                            mirror=mirror,
                            recorded_digests=recorded_digests,
                            fetcher=fetcher,
                        )
                        content = pinned_compose.encode("utf-8")
                task_files[rel] = content

            materialized_tasks.append(
                _MaterializedTask(
                    task_id=task_id,
                    split=assigned_split,
                    files=task_files,
                )
            )

        split_counts = {
            "train": sum(1 for task in materialized_tasks if task.split == "train"),
            "test": sum(1 for task in materialized_tasks if task.split == "test"),
            "validation": sum(
                1 for task in materialized_tasks if task.split == "validation"
            ),
        }

        withheld_globs = ["tasks/*/steps/**"] if has_steps_files else []
        certifiable, cert_notes = _evaluate_certifiable(materialized_tasks)
        all_notes: list[str] = [*quarantine_notes, *cert_notes]
        if sampled_tree:
            all_notes.append(
                f"Upstream file tree exceeded MAX_FILES; sampled the first {_HARBOR_SAMPLE_MAX_ITEMS:,} files and dropped any partial task directories."
            )
        if truncated:
            all_notes.append(
                f"Upstream dataset truncated to {MAX_IMPORT_TASKS} tasks to satisfy "
                f"ALK certification limit (MAX_PACKAGE_TASKS={MAX_IMPORT_TASKS})."
            )

        manifest_toml = _render_manifest_toml(
            ref=ref,
            spdx=spdx,
            split_counts=split_counts,
            task_count=len(materialized_tasks),
            withheld_globs=withheld_globs,
            probe=probe,
        )
        notice_text = _render_notice(
            ref=ref,
            spdx=spdx,
            upstream_notice=upstream_notice,
        )
        pin_payload = _build_and_validate_pin(
            ref=ref,
            oci_digests=recorded_digests,
            spdx=spdx,
            tier=tier,
        )

        dest_path = Path(dest)
        loaded_manifest = _write_and_validate_staged_package(
            dest_path,
            manifest_toml=manifest_toml,
            notice_text=notice_text,
            pin_payload=pin_payload,
            tasks=materialized_tasks,
        )

        return ImportResult(
            package_dir=dest_path,
            manifest=loaded_manifest,
            pin=pin_payload,
            certifiable=certifiable,
            tier=tier,
            notes=tuple(all_notes),
        )


register(HarborImporter())
