"""Upstream τ-bench and τ²-bench pinned source resolution, DB hashing, and isolated loaders.

Loads real upstream tasks, policies/wikis, databases, tool implementations, and
upstream ``tau2`` evaluators from pinned local checkouts or SHA-256-verified HTTPS
pinned archives with ZERO hard dependency on ``litellm``, ``loguru``, ``deepdiff``,
``addict``, ``toml``, ``docstring_parser``, ``pandas``, or ``elevenlabs``.
"""

from __future__ import annotations

import abc
import copy
import hashlib
import importlib.util
import json
import logging
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import types
import urllib.parse
import urllib.request
import zipfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from ._errors import BenchError

try:
    import tomllib  # Python 3.11+
except ModuleNotFoundError:  # pragma: no cover - Python 3.10 fallback
    try:
        import tomli as tomllib  # type: ignore[import-not-found,no-redef]
    except ModuleNotFoundError:
        tomllib = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

SOURCE_MODE_UPSTREAM_CHECKOUT = "upstream_checkout"
SOURCE_MODE_PINNED_ARCHIVE = "pinned_archive"
SOURCE_MODE_BUNDLED_FIXTURES = "bundled_fixtures"

DB_HASH_ALGO_TAU_BENCH = "tau_bench_consistent_hash"
DB_HASH_ALGO_TAU2 = "tau2_dict_hash"
DB_HASH_ALGO_CANONICAL_JSON = "canonical_json"

ENV_TAU_BENCH_PATH = "ALK_TAU_BENCH_PATH"
ENV_TAU2_BENCH_PATH = "ALK_TAU2_BENCH_PATH"

MAX_ARCHIVE_MEMBERS = 5000
MAX_ARCHIVE_TOTAL_BYTES = 256 * 1024 * 1024  # 256 MiB decompression-bomb cap
MAX_ARCHIVE_DOWNLOAD_BYTES = 256 * 1024 * 1024  # 256 MiB download stream cap

ALLOWED_PINNED_ARCHIVE_HOSTS: frozenset[str] = frozenset(
    {
        "github.com",
        "codeload.github.com",
        "objects.githubusercontent.com",
    }
)

RepoKind = Literal["tau_bench", "tau2_bench"]
TauBenchDomain = Literal["retail", "airline"]
Tau2Domain = Literal["telecom", "retail", "airline", "banking_knowledge"]
TaskSplit = Literal["train", "validation", "test", "full_extra"]

_IMPORT_LOCK = threading.RLock()
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_HEX40_RE = re.compile(r"^[0-9a-f]{40}$")
_ALLOWLISTED_COMMIT_REPOS: frozenset[str] = frozenset(
    {
        "sierra-research/tau-bench",
        "sierra-research/tau2-bench",
    }
)

_PINNED_COMMIT_ARCHIVE_RE = re.compile(
    r"^/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/archive/[0-9a-f]{40}\.(tar\.gz|tgz|zip)$",
    re.IGNORECASE,
)
_PINNED_TAG_ARCHIVE_RE = re.compile(
    r"^/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/archive/refs/tags/v?[0-9]+\.[0-9]+(?:\.[0-9]+)?(?:[-+][A-Za-z0-9_.-]+)?\.(tar\.gz|tgz|zip)$",
    re.IGNORECASE,
)
_PINNED_CODELOAD_COMMIT_RE = re.compile(
    r"^/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/(?:tar\.gz|zip)/[0-9a-f]{40}$",
    re.IGNORECASE,
)
_PINNED_CODELOAD_TAG_RE = re.compile(
    r"^/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/(?:tar\.gz|zip)/refs/tags/v?[0-9]+\.[0-9]+(?:\.[0-9]+)?(?:[-+][A-Za-z0-9_.-]+)?$",
    re.IGNORECASE,
)
_PINNED_GENERIC_ARTIFACT_RE = re.compile(
    r"^/(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+(?:-[0-9a-f]{40}|-v[0-9]+\.[0-9]+(?:\.[0-9]+)?)\.(tar\.gz|tgz|zip)$",
    re.IGNORECASE,
)
_FORBIDDEN_REF_TOKENS = frozenset({"main", "master", "head", "latest"})

_TAU_BENCH_NON_MUTATING_NAMES = frozenset(
    {
        "think",
        "calculate",
        "transfer_to_human_agents",
    }
)
_TAU_BENCH_NON_MUTATING_PREFIXES = ("get_", "find_", "list_", "search_")
_TAU_BENCH_MUTATING_PREFIXES = (
    "cancel_",
    "exchange_",
    "modify_",
    "return_",
    "book_",
    "send_",
    "update_",
)

_TAU2_BENCHMARK_DOMAINS: dict[str, Tau2Domain] = {
    "tau2-bench": "telecom",
    "tau2-bench-telecom": "telecom",
    "tau2-bench-retail": "retail",
    "tau2-bench-airline": "airline",
    "tau2-bench-banking-knowledge": "banking_knowledge",
}
_TAU_BENCH_DOMAINS: dict[str, TauBenchDomain] = {
    "tau-bench-retail": "retail",
    "tau-bench-airline": "airline",
}

_TAU2_CORE_SRC_FILES: tuple[str, ...] = (
    "tau2/config.py",
    "tau2/voice_config.py",
    "tau2/utils/__init__.py",
    "tau2/utils/utils.py",
    "tau2/utils/io_utils.py",
    "tau2/utils/pydantic_utils.py",
    "tau2/data_model/audio.py",
    "tau2/data_model/audio_effects.py",
    "tau2/data_model/message.py",
    "tau2/data_model/tasks.py",
    "tau2/environment/db.py",
    "tau2/environment/tool.py",
    "tau2/environment/toolkit.py",
    "tau2/environment/environment.py",
)

_TAU2_DOMAIN_SRC_FILES: dict[str, tuple[str, ...]] = {
    "telecom": (
        "tau2/domains/telecom/__init__.py",
        "tau2/domains/telecom/utils.py",
        "tau2/domains/telecom/data_model.py",
        "tau2/domains/telecom/user_data_model.py",
        "tau2/domains/telecom/tools.py",
        "tau2/domains/telecom/user_tools.py",
        "tau2/domains/telecom/environment.py",
    ),
    "retail": (
        "tau2/domains/retail/__init__.py",
        "tau2/domains/retail/utils.py",
        "tau2/domains/retail/data_model.py",
        "tau2/domains/retail/tools.py",
        "tau2/domains/retail/environment.py",
    ),
    "airline": (
        "tau2/domains/airline/__init__.py",
        "tau2/domains/airline/utils.py",
        "tau2/domains/airline/data_model.py",
        "tau2/domains/airline/tools.py",
        "tau2/domains/airline/environment.py",
    ),
    "banking_knowledge": (
        "tau2/domains/banking_knowledge/__init__.py",
        "tau2/domains/banking_knowledge/utils.py",
        "tau2/domains/banking_knowledge/data_model.py",
        "tau2/domains/banking_knowledge/db_query.py",
        "tau2/domains/banking_knowledge/tools.py",
        "tau2/domains/banking_knowledge/retrieval_mixins.py",
        "tau2/domains/banking_knowledge/retrieval_toolkits.py",
        "tau2/domains/banking_knowledge/retrieval.py",
        "tau2/domains/banking_knowledge/environment.py",
        "tau2/knowledge/registry.py",
        "tau2/knowledge/pipeline.py",
        "tau2/knowledge/retrievers/__init__.py",
        "tau2/knowledge/retrievers/base.py",
        "tau2/knowledge/retrievers/grep_retriever.py",
    ),
}

_TAU2_DOMAIN_WORLD_DATA_FILES: dict[str, tuple[str, ...]] = {
    "telecom": (
        "data/tau2/domains/telecom/db.toml",
        "data/tau2/domains/telecom/user_db.toml",
        "data/tau2/domains/telecom/main_policy.md",
        "data/tau2/domains/telecom/tech_support_manual.md",
        "data/tau2/domains/telecom/tech_support_workflow.md",
        "data/tau2/domains/telecom/main_policy_solo.md",
        "data/tau2/domains/telecom/tech_support_workflow_solo.md",
    ),
    "retail": (
        "data/tau2/domains/retail/db.json",
        "data/tau2/domains/retail/policy.md",
    ),
    "airline": (
        "data/tau2/domains/airline/db.json",
        "data/tau2/domains/airline/policy.md",
    ),
    "banking_knowledge": ("data/tau2/domains/banking_knowledge/db.json",),
}

_TAU2_DOMAIN_WORLD_DATA_DIRS: dict[str, tuple[str, ...]] = {
    "banking_knowledge": (
        "data/tau2/domains/banking_knowledge/prompts",
        "data/tau2/domains/banking_knowledge/documents",
    ),
}


# --- Exact Upstream DB Hashing -------------------------------------------------------


def tau_bench_to_hashable(item: Any) -> Any:
    """Recursively convert dicts/lists/sets into hashable tuples matching ``tau_bench/envs/base.py``."""
    if isinstance(item, dict):
        return tuple(
            (key, tau_bench_to_hashable(value)) for key, value in sorted(item.items())
        )
    if isinstance(item, list):
        return tuple(tau_bench_to_hashable(element) for element in item)
    if isinstance(item, set):
        return tuple(sorted(tau_bench_to_hashable(element) for element in item))
    return item


def compute_upstream_tau_bench_db_hash(data: Any) -> str:
    """Compute exact upstream ``tau_bench`` DB hash: ``sha256(str(to_hashable(data)))``."""
    return hashlib.sha256(str(tau_bench_to_hashable(data)).encode("utf-8")).hexdigest()


def compute_tau2_db_hash(data: Any) -> str:
    """Compute exact upstream ``tau2-bench`` DB hash: ``sha256(json.dumps(obj, sort_keys=True, default=str))``."""
    payload = data.model_dump() if hasattr(data, "model_dump") else data
    hash_string = json.dumps(payload, sort_keys=True, default=str)
    return hashlib.sha256(hash_string.encode("utf-8")).hexdigest()


def _canonical_json_normalize(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {
            str(k): _canonical_json_normalize(v)
            for k, v in sorted(value.items(), key=lambda kv: str(kv[0]))
        }
    if isinstance(value, set):
        normalized = [_canonical_json_normalize(item) for item in value]
        return sorted(
            normalized, key=lambda item: json.dumps(item, sort_keys=True, default=str)
        )
    if isinstance(value, (list, tuple)):
        return [_canonical_json_normalize(item) for item in value]
    return value


def _compute_canonical_json_db_hash(data: Any) -> str:
    payload = data.model_dump() if hasattr(data, "model_dump") else data
    normalized = _canonical_json_normalize(payload)
    raw = json.dumps(
        normalized, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def compute_db_hash_by_algorithm(data: Any, algorithm: str) -> str:
    """Compute a DB state SHA-256 digest using the specified upstream algorithm."""
    if algorithm == DB_HASH_ALGO_TAU_BENCH:
        return compute_upstream_tau_bench_db_hash(data)
    if algorithm == DB_HASH_ALGO_TAU2:
        return compute_tau2_db_hash(data)
    if algorithm == DB_HASH_ALGO_CANONICAL_JSON:
        return _compute_canonical_json_db_hash(data)
    raise BenchError(
        f"unsupported db_hash_algorithm {algorithm!r}; expected one of "
        f"({DB_HASH_ALGO_TAU_BENCH!r}, {DB_HASH_ALGO_TAU2!r}, {DB_HASH_ALGO_CANONICAL_JSON!r})"
    )


# --- Safe Archive Extraction (Decompression-Bomb + Traversal/Symlink Protected) ------


def _validate_archive_member_path(name: str, dest_root: Path) -> Path:
    if not name or "\x00" in name:
        raise BenchError(f"unsafe archive member path: {name!r}")
    normalized = name.replace("\\", "/")
    if normalized.startswith("/") or normalized.startswith("~"):
        raise BenchError(f"archive member uses absolute path: {name!r}")
    pure = Path(normalized)
    if pure.is_absolute() or pure.drive:
        raise BenchError(
            f"archive member uses absolute or drive-qualified path: {name!r}"
        )
    parts = [part for part in pure.parts if part not in ("", ".")]
    if any(part == ".." for part in parts):
        raise BenchError(f"archive member contains path traversal '..': {name!r}")
    target = (dest_root.joinpath(*parts) if parts else dest_root).resolve()
    dest_resolved = dest_root.resolve()
    try:
        target.relative_to(dest_resolved)
    except ValueError as exc:
        raise BenchError(
            f"archive member escapes destination directory: {name!r}"
        ) from exc
    return target


def _stream_copy_bounded(
    src_fp: Any,
    dst_fp: Any,
    *,
    remaining_budget: int,
    member_name: str,
) -> int:
    written = 0
    while True:
        chunk = src_fp.read(65536)
        if not chunk:
            break
        written += len(chunk)
        if written > remaining_budget:
            raise BenchError(
                f"archive exceeds maximum uncompressed size ({MAX_ARCHIVE_TOTAL_BYTES} bytes) "
                f"while extracting {member_name!r}"
            )
        dst_fp.write(chunk)
    return written


def safe_extract_tar_gz(
    archive_path: str | Path,
    dest_dir: str | Path,
    *,
    max_members: int = MAX_ARCHIVE_MEMBERS,
    max_total_bytes: int = MAX_ARCHIVE_TOTAL_BYTES,
) -> Path:
    """Safely extract a tar/tar.gz archive with traversal, symlink, and decompression-bomb guards."""
    src = Path(archive_path).expanduser().resolve()
    dest = Path(dest_dir).expanduser().resolve()
    if not src.is_file():
        raise BenchError(f"archive file does not exist: {src}")
    dest.mkdir(parents=True, exist_ok=True)

    try:
        with tarfile.open(src, mode="r:*") as tf:
            members = tf.getmembers()
            if len(members) > max_members:
                raise BenchError(
                    f"archive member count ({len(members)}) exceeds limit ({max_members})"
                )

            validated: list[tuple[tarfile.TarInfo, Path]] = []
            declared_total = 0
            for member in members:
                if member.issym() or member.islnk():
                    raise BenchError(
                        f"archive member {member.name!r} is a symlink or hardlink (rejected)"
                    )
                if (
                    member.isdev()
                    or member.ischr()
                    or member.isblk()
                    or member.isfifo()
                ):
                    raise BenchError(
                        f"archive member {member.name!r} is a device/fifo node (rejected)"
                    )
                if not (member.isreg() or member.isdir()):
                    raise BenchError(
                        f"archive member {member.name!r} has unsupported entry type (rejected)"
                    )
                if member.size < 0 or member.size > max_total_bytes:
                    raise BenchError(
                        f"archive member {member.name!r} has invalid size {member.size}"
                    )
                declared_total += member.size
                if declared_total > max_total_bytes:
                    raise BenchError(
                        f"archive declared uncompressed size ({declared_total}) exceeds limit ({max_total_bytes})"
                    )
                target = _validate_archive_member_path(member.name, dest)
                validated.append((member, target))

            bytes_written = 0
            for member, target in validated:
                if member.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                elif member.isreg():
                    target.parent.mkdir(parents=True, exist_ok=True)
                    extracted = tf.extractfile(member)
                    if extracted is None:
                        raise BenchError(f"failed to read tar member {member.name!r}")
                    with extracted, open(target, "wb") as out_fp:
                        bytes_written += _stream_copy_bounded(
                            extracted,
                            out_fp,
                            remaining_budget=max_total_bytes - bytes_written,
                            member_name=member.name,
                        )
    except BenchError:
        raise
    except (tarfile.TarError, OSError) as exc:
        raise BenchError(f"failed to extract tar archive {src}: {exc}") from exc
    return dest


def safe_extract_zip(
    archive_path: str | Path,
    dest_dir: str | Path,
    *,
    max_members: int = MAX_ARCHIVE_MEMBERS,
    max_total_bytes: int = MAX_ARCHIVE_TOTAL_BYTES,
) -> Path:
    """Safely extract a zip archive with traversal, symlink, and decompression-bomb guards."""
    src = Path(archive_path).expanduser().resolve()
    dest = Path(dest_dir).expanduser().resolve()
    if not src.is_file():
        raise BenchError(f"archive file does not exist: {src}")
    dest.mkdir(parents=True, exist_ok=True)

    try:
        with zipfile.ZipFile(src, mode="r") as zf:
            infos = zf.infolist()
            if len(infos) > max_members:
                raise BenchError(
                    f"zip archive member count ({len(infos)}) exceeds limit ({max_members})"
                )

            validated: list[tuple[zipfile.ZipInfo, Path]] = []
            declared_total = 0
            for info in infos:
                mode = (info.external_attr >> 16) & 0xFFFF
                if stat.S_ISLNK(mode):
                    raise BenchError(
                        f"zip archive member {info.filename!r} is a symlink (rejected)"
                    )
                if info.file_size < 0 or info.file_size > max_total_bytes:
                    raise BenchError(
                        f"zip member {info.filename!r} has invalid size {info.file_size}"
                    )
                declared_total += info.file_size
                if declared_total > max_total_bytes:
                    raise BenchError(
                        f"zip declared uncompressed size ({declared_total}) exceeds limit ({max_total_bytes})"
                    )
                target = _validate_archive_member_path(info.filename, dest)
                validated.append((info, target))

            bytes_written = 0
            for info, target in validated:
                if info.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with zf.open(info, "r") as in_fp, open(target, "wb") as out_fp:
                        bytes_written += _stream_copy_bounded(
                            in_fp,
                            out_fp,
                            remaining_budget=max_total_bytes - bytes_written,
                            member_name=info.filename,
                        )
    except BenchError:
        raise
    except (zipfile.BadZipFile, OSError) as exc:
        raise BenchError(f"failed to extract zip archive {src}: {exc}") from exc
    return dest


# --- Pinned Source Resolution & Secure Cache -----------------------------------------


@dataclass(frozen=True)
class ResolvedUpstreamSource:
    root_dir: Path
    source_mode: str
    upstream_revision: str
    source_digest: str
    repo_kind: RepoKind
    is_dirty: bool = False
    dirty_files: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "root_dir": str(self.root_dir),
            "source_mode": self.source_mode,
            "upstream_revision": self.upstream_revision,
            "source_digest": self.source_digest,
            "repo_kind": self.repo_kind,
            "is_dirty": self.is_dirty,
            "dirty_files": list(self.dirty_files),
        }


_IGNORED_GIT_DIRTY_BASENAMES = frozenset({".DS_Store", ".alk-generated.Dockerfile"})
_IGNORED_GIT_DIRTY_SUFFIXES = frozenset({".pyc", ".pyo"})
_FORBIDDEN_CACHED_TREE_SUFFIXES = frozenset({".pyc", ".pyo", ".so", ".dylib"})


def _is_ignored_dirty_path(rel_path: str) -> bool:
    parts = Path(rel_path).parts
    if not parts:
        return True
    if "__pycache__" in parts:
        return True
    name = parts[-1]
    if name in _IGNORED_GIT_DIRTY_BASENAMES:
        return True
    if Path(name).suffix.lower() in _IGNORED_GIT_DIRTY_SUFFIXES:
        return True
    return False


def _detect_git_dirty_files(root_dir: Path, repo_kind: RepoKind) -> tuple[str, ...]:
    """Return uncommitted/untracked files under benchmark code/data dirs in a git checkout."""
    if not (root_dir / ".git").exists():
        return ()
    scoped_paths = ("tau_bench",) if repo_kind == "tau_bench" else ("src/tau2", "data")
    try:
        proc = subprocess.run(
            [
                "git",
                "-C",
                str(root_dir),
                "status",
                "--porcelain",
                "--untracked-files=all",
                "--",
                *scoped_paths,
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return ()
    if proc.returncode != 0:
        return ()
    dirty: list[str] = []
    for raw_line in proc.stdout.splitlines():
        if len(raw_line) < 4:
            continue
        path_spec = raw_line[3:].strip()
        if not path_spec:
            continue
        candidates = (
            [part.strip().strip('"') for part in path_spec.split(" -> ")]
            if " -> " in path_spec
            else [path_spec.strip('"')]
        )
        for rel in candidates:
            if rel and not _is_ignored_dirty_path(rel):
                dirty.append(rel)
    return tuple(sorted(set(dirty)))


def _repo_kind_for_benchmark(benchmark_id: str) -> RepoKind | None:
    if benchmark_id in _TAU_BENCH_DOMAINS:
        return "tau_bench"
    if benchmark_id in _TAU2_BENCHMARK_DOMAINS:
        return "tau2_bench"
    return None


def _detect_git_revision(root_dir: Path) -> str:
    """Read git HEAD commit SHA directly from ``.git`` without spawning subprocesses."""
    git_entry = root_dir / ".git"
    if git_entry.is_file():
        try:
            text = git_entry.read_text(encoding="utf-8").strip()
            if text.startswith("gitdir:"):
                raw_dir = text.split(":", 1)[1].strip()
                git_dir = Path(raw_dir)
                if not git_dir.is_absolute():
                    git_dir = (root_dir / git_dir).resolve()
            else:
                return "local-checkout"
        except OSError:
            return "local-checkout"
    elif git_entry.is_dir():
        git_dir = git_entry
    else:
        return "local-checkout"

    head_file = git_dir / "HEAD"
    if not head_file.is_file():
        return "local-checkout"
    try:
        head_text = head_file.read_text(encoding="utf-8").strip()
    except OSError:
        return "local-checkout"

    if head_text.startswith("ref:"):
        ref_rel = head_text.split(":", 1)[1].strip()
        ref_file = git_dir / ref_rel
        if ref_file.is_file():
            try:
                sha = ref_file.read_text(encoding="utf-8").strip()
                if re.fullmatch(r"[0-9a-fA-F]{7,40}", sha):
                    return sha.lower()
            except OSError:
                pass
        packed = git_dir / "packed-refs"
        if packed.is_file():
            try:
                for line in packed.read_text(encoding="utf-8").splitlines():
                    line = line.strip()
                    if not line or line.startswith("#") or line.startswith("^"):
                        continue
                    parts = line.split()
                    if len(parts) >= 2 and parts[1] == ref_rel:
                        return parts[0].lower()
            except OSError:
                pass
        return "local-checkout"

    if re.fullmatch(r"[0-9a-fA-F]{7,40}", head_text):
        return head_text.lower()
    return "local-checkout"


def _compute_tree_sha256(
    root_dir: Path, *, exclude_names: frozenset[str] = frozenset()
) -> str:
    """Compute canonical SHA-256 hex digest over all files inside ``root_dir``.

    Fails closed if any symlink or compiled bytecode/shared-library artifact
    (``__pycache__``, ``.pyc``, ``.pyo``, ``.so``, ``.dylib``) is present.
    """
    hasher = hashlib.sha256()
    files: list[Path] = []
    for p in root_dir.rglob("*"):
        if p.is_symlink():
            raise BenchError(f"unexpected symlink inside cached tree: {p}")
        rel_parts = p.relative_to(root_dir).parts
        if "__pycache__" in rel_parts:
            raise BenchError(f"forbidden __pycache__ artifact inside cached tree: {p}")
        if not p.is_file():
            continue
        if p.name in exclude_names:
            continue
        if p.suffix.lower() in _FORBIDDEN_CACHED_TREE_SUFFIXES:
            raise BenchError(
                f"forbidden compiled/bytecode artifact inside cached tree: {p}"
            )
        files.append(p)
    for file_path in sorted(files, key=lambda p: p.relative_to(root_dir).as_posix()):
        rel = file_path.relative_to(root_dir).as_posix()
        hasher.update(rel.encode("utf-8"))
        hasher.update(b"\x00")
        hasher.update(file_path.read_bytes())
        hasher.update(b"\x00")
    return hasher.hexdigest()


def derive_banking_read_log_allowlist(
    gold_actions: Sequence[Mapping[str, Any]] | None,
) -> set[str] | None:
    """Extract discoverable agent tool names from gold ``call_discoverable_agent_tool`` actions.

    Matches upstream ``tau2/runner/build.py:_derive_read_log_allowlist`` so
    ``banking_knowledge`` logs required read-only discoverable tool calls
    identically to upstream without penalizing extra exploratory reads.
    """
    if not gold_actions:
        return None
    allowlist: set[str] = set()
    for action in gold_actions:
        if not isinstance(action, Mapping):
            continue
        if str(action.get("name") or "") != "call_discoverable_agent_tool":
            continue
        args = action.get("arguments")
        if not isinstance(args, Mapping):
            args = action.get("kwargs")
        if not isinstance(args, Mapping):
            continue
        tool_name = args.get("agent_tool_name") or args.get("tool_name")
        if isinstance(tool_name, str) and tool_name.strip():
            allowlist.add(tool_name.strip())
    return allowlist or None


def _compute_directory_source_digest(
    root_dir: Path,
    repo_kind: RepoKind,
    *,
    domain: str | None = None,
) -> str:
    """Compute canonical ``sha256:<64hex>`` digest over the upstream benchmark files."""
    hasher = hashlib.sha256()
    if repo_kind == "tau_bench":
        roots = [root_dir / "tau_bench" / "envs"]
    else:
        roots = [
            root_dir / "data" / "tau2" / "domains",
            root_dir / "src" / "tau2" / "domains",
            root_dir / "src" / "tau2" / "environment",
            root_dir / "src" / "tau2" / "data_model",
            root_dir / "src" / "tau2" / "utils",
        ]
        if domain == "banking_knowledge":
            roots.append(root_dir / "src" / "tau2" / "knowledge")

    collected: list[Path] = []
    for base in roots:
        if not base.exists():
            continue
        for p in base.rglob("*"):
            if not p.is_file():
                continue
            if "__pycache__" in p.parts or p.suffix == ".pyc":
                continue
            collected.append(p)

    if not collected:
        raise BenchError(
            f"upstream {repo_kind} checkout at {root_dir} contains no domain files"
        )

    for file_path in sorted(
        collected, key=lambda p: p.relative_to(root_dir).as_posix()
    ):
        rel = file_path.relative_to(root_dir).as_posix()
        hasher.update(rel.encode("utf-8"))
        hasher.update(b"\x00")
        hasher.update(file_path.read_bytes())
        hasher.update(b"\x00")
    return "sha256:" + hasher.hexdigest()


def _validate_checkout_layout(root_dir: Path, repo_kind: RepoKind) -> Path:
    candidates = [root_dir]
    if root_dir.is_dir():
        children = [
            p for p in root_dir.iterdir() if p.is_dir() and not p.name.startswith(".")
        ]
        if len(children) == 1:
            candidates.append(children[0])

    for candidate in candidates:
        if repo_kind == "tau_bench":
            if (candidate / "tau_bench" / "envs" / "retail").is_dir() or (
                candidate / "tau_bench" / "envs" / "airline"
            ).is_dir():
                return candidate
        else:
            if (candidate / "src" / "tau2" / "domains").is_dir() and (
                candidate / "data" / "tau2" / "domains"
            ).is_dir():
                return candidate

    raise BenchError(f"path {root_dir} does not look like a valid {repo_kind} checkout")


def _is_allowlisted_immutable_commit_url(url: str, pinned_ref: str) -> bool:
    """Return True iff ``url`` is an immutable 40-hex commit archive of an official tau repo."""
    if not _HEX40_RE.match(pinned_ref.strip().lower()):
        return False
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or host not in {"github.com", "codeload.github.com"}:
        return False
    segments = [seg.lower() for seg in parsed.path.split("/") if seg]
    if len(segments) < 3:
        return False
    return f"{segments[0]}/{segments[1]}" in _ALLOWLISTED_COMMIT_REPOS


def _normalize_expected_sha256(expected_sha256: str | None) -> str:
    if not expected_sha256 or not isinstance(expected_sha256, str):
        raise BenchError(
            "pinned_archive_url requires a valid 64-hex expected_sha256 digest"
        )
    cleaned = expected_sha256.strip().lower()
    if cleaned.startswith("sha256:"):
        cleaned = cleaned[len("sha256:") :]
    if not _HEX64_RE.match(cleaned):
        raise BenchError(
            f"expected_sha256 must be a 64-character hex digest, got {expected_sha256!r}"
        )
    return cleaned


def _validate_pinned_archive_url(url: str) -> tuple[str, str]:
    """Strict HTTPS + host allowlist for immutable pinned archive URLs."""
    if not isinstance(url, str) or not url.strip():
        raise BenchError("pinned_archive_url must be a non-empty HTTPS URL")
    cleaned = url.strip()
    parsed = urllib.parse.urlparse(cleaned)
    if parsed.scheme != "https":
        raise BenchError(
            f"pinned_archive_url must use https:// scheme, got {parsed.scheme!r}"
        )
    if not parsed.netloc or parsed.username or parsed.password:
        raise BenchError(f"pinned_archive_url has invalid authority: {cleaned!r}")
    host = (parsed.hostname or "").lower()
    if host not in ALLOWED_PINNED_ARCHIVE_HOSTS:
        raise BenchError(
            f"pinned_archive_url host {host!r} is not in allowlisted hosts "
            f"{sorted(ALLOWED_PINNED_ARCHIVE_HOSTS)}"
        )
    if parsed.query or parsed.fragment:
        raise BenchError(
            f"pinned_archive_url must not contain query strings or fragments: {cleaned!r}"
        )
    path = parsed.path
    path_lower = path.lower()
    if "/refs/heads/" in path_lower:
        raise BenchError(
            f"unpinned branch archive URL is rejected ({cleaned!r}); "
            "pin to a 40-hex commit SHA or immutable release tag archive"
        )
    path_segments = [seg.lower() for seg in path.split("/") if seg]
    for seg in path_segments:
        stem = re.sub(r"\.(tar\.gz|tgz|zip)$", "", seg)
        if stem in _FORBIDDEN_REF_TOKENS:
            raise BenchError(
                f"unpinned branch/HEAD archive URL is rejected ({cleaned!r}); "
                "pin to a 40-hex commit SHA or immutable release tag archive"
            )

    if _PINNED_COMMIT_ARCHIVE_RE.match(path):
        sha = re.sub(r"\.(tar\.gz|tgz|zip)$", "", path.rsplit("/", 1)[-1]).lower()
        return cleaned, sha
    if _PINNED_TAG_ARCHIVE_RE.match(path):
        tag = re.sub(r"\.(tar\.gz|tgz|zip)$", "", path.rsplit("/", 1)[-1])
        return cleaned, tag
    if host == "codeload.github.com" and _PINNED_CODELOAD_COMMIT_RE.match(path):
        sha = path.rsplit("/", 1)[-1].lower()
        return cleaned, sha
    if host == "codeload.github.com" and _PINNED_CODELOAD_TAG_RE.match(path):
        tag = path.rsplit("/", 1)[-1]
        return cleaned, tag
    if _PINNED_GENERIC_ARTIFACT_RE.match(path):
        fname = re.sub(r"\.(tar\.gz|tgz|zip)$", "", path.rsplit("/", 1)[-1])
        m = re.search(
            r"([0-9a-f]{40}|v[0-9]+\.[0-9]+(?:\.[0-9]+)?)$", fname, re.IGNORECASE
        )
        extracted_ref = m.group(1).lower() if m else fname
        return cleaned, extracted_ref

    raise BenchError(
        f"unpinned archive URL path is rejected ({cleaned!r}); URL must match an HTTPS "
        "pinned 40-hex commit SHA or semver release tag archive (.tar.gz/.tgz/.zip)"
    )


class _PinnedHttpsRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Rejects any HTTP redirect to a non-HTTPS or non-allowlisted host."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        parsed = urllib.parse.urlparse(newurl)
        host = (parsed.hostname or "").lower()
        if parsed.scheme != "https" or host not in ALLOWED_PINNED_ARCHIVE_HOSTS:
            raise BenchError(
                f"redirect to disallowed target rejected: {newurl!r} "
                f"(allowed hosts: {sorted(ALLOWED_PINNED_ARCHIVE_HOSTS)})"
            )
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open_pinned_https_url(url: str, *, timeout: int = 30) -> Any:
    opener = urllib.request.build_opener(_PinnedHttpsRedirectHandler())
    return opener.open(url, timeout=timeout)


def _prepare_secure_cache_root(cache_dir: str | Path | None) -> Path:
    """Create and verify a per-user ``0700`` cache root directory (checking symlink BEFORE resolve!)."""
    raw_path = (
        Path(cache_dir).expanduser()
        if cache_dir is not None
        else (Path.home() / ".cache" / "fi_alk" / "upstream_tau")
    )
    if raw_path.is_symlink():
        raise BenchError(f"cache_dir must not be a symlink: {raw_path}")
    cache_base = raw_path.resolve()
    if cache_base.exists():
        if cache_base.is_symlink() or not cache_base.is_dir():
            raise BenchError(f"cache_dir must be a real directory: {cache_base}")
    else:
        cache_base.mkdir(parents=True, mode=0o700, exist_ok=True)
    os.chmod(cache_base, 0o700)
    st = os.lstat(cache_base)
    if hasattr(os, "getuid") and st.st_uid != os.getuid():
        raise BenchError(
            f"cache_dir {cache_base} is not owned by current user (uid={os.getuid()})"
        )
    if stat.S_IMODE(st.st_mode) & 0o077:
        raise BenchError(
            f"cache_dir {cache_base} permissions are too permissive (expected 0700)"
        )
    return cache_base


def _verify_cached_extract_dir(
    extract_dir: Path,
    *,
    marker_name: str,
    expected_hex: str,
) -> bool:
    """Verify an existing cache directory's archive_sha256 and extracted tree SHA-256."""
    marker_file = extract_dir / marker_name
    if not (
        extract_dir.is_dir() and not extract_dir.is_symlink() and marker_file.is_file()
    ):
        return False
    try:
        marker_data = json.loads(marker_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise BenchError(
            f"corrupted archive cache marker {marker_file}: {exc}"
        ) from exc
    if not isinstance(marker_data, Mapping):
        raise BenchError(f"invalid archive cache marker {marker_file}")
    if (
        marker_data.get("archive_sha256") != expected_hex
        or marker_data.get("source_digest") != f"sha256:{expected_hex}"
    ):
        raise BenchError(
            f"cached archive digest mismatch in {extract_dir} "
            f"(expected sha256:{expected_hex}, got {marker_data.get('source_digest')!r})"
        )
    expected_tree_sha = marker_data.get("tree_sha256")
    if not isinstance(expected_tree_sha, str) or not _HEX64_RE.match(expected_tree_sha):
        raise BenchError(f"missing/invalid tree_sha256 in cache marker {marker_file}")
    actual_tree_sha = _compute_tree_sha256(
        extract_dir, exclude_names=frozenset({marker_name})
    )
    if actual_tree_sha != expected_tree_sha:
        raise BenchError(
            f"cached archive tree integrity mismatch in {extract_dir} "
            f"(expected {expected_tree_sha}, got {actual_tree_sha})"
        )
    return True


def resolve_upstream_tau_source(
    benchmark_id: str,
    *,
    upstream_source_path: str | Path | None = None,
    pinned_archive_url: str | None = None,
    expected_sha256: str | None = None,
    cache_dir: str | Path | None = None,
    max_download_bytes: int = MAX_ARCHIVE_DOWNLOAD_BYTES,
    allow_dirty: bool = False,
) -> ResolvedUpstreamSource | None:
    """Resolve a pinned upstream τ-bench or τ²-bench checkout or verified HTTPS archive."""
    repo_kind = _repo_kind_for_benchmark(benchmark_id)
    if repo_kind is None:
        return None
    resolved_domain: str | None = (
        _TAU2_BENCHMARK_DOMAINS.get(benchmark_id)
        if repo_kind == "tau2_bench"
        else _TAU_BENCH_DOMAINS.get(benchmark_id)
    )

    def _build_local_checkout_source(root: Path) -> ResolvedUpstreamSource:
        dirty_files = _detect_git_dirty_files(root, repo_kind)
        if dirty_files and not allow_dirty:
            preview = ", ".join(dirty_files[:5])
            suffix = f" (+{len(dirty_files) - 5} more)" if len(dirty_files) > 5 else ""
            raise BenchError(
                f"upstream {repo_kind} checkout at {root} has uncommitted benchmark "
                f"changes ({preview}{suffix}); clean the checkout or pass allow_dirty=True"
            )
        return ResolvedUpstreamSource(
            root_dir=root,
            source_mode=SOURCE_MODE_UPSTREAM_CHECKOUT,
            upstream_revision=_detect_git_revision(root),
            source_digest=_compute_directory_source_digest(
                root, repo_kind, domain=resolved_domain
            ),
            repo_kind=repo_kind,
            is_dirty=bool(dirty_files),
            dirty_files=dirty_files,
        )

    # 1. Explicit local checkout path
    if upstream_source_path is not None:
        raw_root = Path(upstream_source_path).expanduser().resolve()
        if not raw_root.exists():
            raise BenchError(
                f"explicit upstream_source_path does not exist: {raw_root}"
            )
        root = _validate_checkout_layout(raw_root, repo_kind)
        return _build_local_checkout_source(root)

    # 2. Explicit pinned HTTPS archive URL + allowlisted host + SHA-256 + tree-integrity verification
    if pinned_archive_url is not None:
        url, pinned_ref = _validate_pinned_archive_url(pinned_archive_url)
        if expected_sha256 is not None:
            expected_hex: str | None = _normalize_expected_sha256(expected_sha256)
        elif _is_allowlisted_immutable_commit_url(url, pinned_ref):
            expected_hex = None
        else:
            expected_hex = _normalize_expected_sha256(expected_sha256)
        cache_base = _prepare_secure_cache_root(cache_dir)
        marker_name = ".alk_archive_integrity.json"
        resolved_hex = expected_hex
        extract_dir = (
            cache_base / f"{repo_kind}-{expected_hex[:16]}"
            if expected_hex is not None
            else None
        )

        if (
            extract_dir is not None
            and expected_hex is not None
            and _verify_cached_extract_dir(
                extract_dir, marker_name=marker_name, expected_hex=expected_hex
            )
        ):
            root = _validate_checkout_layout(extract_dir, repo_kind)
        else:
            url_lower = url.lower()
            suffix = (
                ".zip"
                if (url_lower.endswith(".zip") or "/zip/" in url_lower)
                else ".tar.gz"
            )
            fd, tmp_name = tempfile.mkstemp(
                prefix="alk_tau_", suffix=suffix, dir=str(cache_base)
            )
            tmp_archive = Path(tmp_name)
            try:
                os.close(fd)
                hasher = hashlib.sha256()
                downloaded_bytes = 0
                try:
                    with (
                        _open_pinned_https_url(url, timeout=30) as resp,
                        open(tmp_archive, "wb") as out_fp,
                    ):
                        while True:
                            chunk = resp.read(65536)
                            if not chunk:
                                break
                            downloaded_bytes += len(chunk)
                            if downloaded_bytes > max_download_bytes:
                                raise BenchError(
                                    f"pinned archive download exceeds size limit "
                                    f"({max_download_bytes} bytes) for {url!r}"
                                )
                            hasher.update(chunk)
                            out_fp.write(chunk)
                except BenchError:
                    raise
                except Exception as exc:
                    raise BenchError(
                        f"failed to download pinned archive {url!r}: {exc}"
                    ) from exc

                actual_hex = hasher.hexdigest()
                if expected_hex is not None and actual_hex != expected_hex:
                    raise BenchError(
                        f"pinned archive SHA-256 mismatch for {url!r}: "
                        f"expected {expected_hex}, got {actual_hex}"
                    )
                resolved_hex = actual_hex
                extract_dir = cache_base / f"{repo_kind}-{resolved_hex[:16]}"
                if _verify_cached_extract_dir(
                    extract_dir, marker_name=marker_name, expected_hex=resolved_hex
                ):
                    root = _validate_checkout_layout(extract_dir, repo_kind)
                else:
                    staging_dir = Path(
                        tempfile.mkdtemp(
                            prefix=f".staging-{repo_kind}-", dir=str(cache_base)
                        )
                    )
                    try:
                        os.chmod(staging_dir, 0o700)
                        if suffix == ".zip":
                            safe_extract_zip(tmp_archive, staging_dir)
                        else:
                            safe_extract_tar_gz(tmp_archive, staging_dir)
                        root_in_staging = _validate_checkout_layout(
                            staging_dir, repo_kind
                        )
                        tree_sha = _compute_tree_sha256(staging_dir)
                        (staging_dir / marker_name).write_text(
                            json.dumps(
                                {
                                    "archive_sha256": resolved_hex,
                                    "source_digest": f"sha256:{resolved_hex}",
                                    "tree_sha256": tree_sha,
                                    "pinned_ref": pinned_ref,
                                },
                                indent=2,
                                sort_keys=True,
                            )
                            + "\n",
                            encoding="utf-8",
                        )
                        # Verify staging tree integrity BEFORE atomic publish
                        _verify_cached_extract_dir(
                            staging_dir,
                            marker_name=marker_name,
                            expected_hex=resolved_hex,
                        )
                        rel = root_in_staging.relative_to(staging_dir)
                        try:
                            # Atomic publish; never clobber an already-valid concurrent cache entry
                            os.rename(str(staging_dir), str(extract_dir))
                        except OSError:
                            # Another process may have published concurrently — verify before reusing
                            shutil.rmtree(staging_dir, ignore_errors=True)
                            if not _verify_cached_extract_dir(
                                extract_dir,
                                marker_name=marker_name,
                                expected_hex=resolved_hex,
                            ):
                                raise BenchError(
                                    f"failed to atomically publish verified cache at {extract_dir}"
                                )
                        root = (extract_dir / rel).resolve()
                    except Exception:
                        if staging_dir.exists():
                            shutil.rmtree(staging_dir, ignore_errors=True)
                        raise
            finally:
                if tmp_archive.exists():
                    tmp_archive.unlink(missing_ok=True)

        rev = _detect_git_revision(root)
        if rev == "local-checkout":
            rev = pinned_ref
        return ResolvedUpstreamSource(
            root_dir=root,
            source_mode=SOURCE_MODE_PINNED_ARCHIVE,
            upstream_revision=rev,
            source_digest=f"sha256:{resolved_hex}",
            repo_kind=repo_kind,
        )

    # 3. Environment variable local checkout path
    env_var = ENV_TAU_BENCH_PATH if repo_kind == "tau_bench" else ENV_TAU2_BENCH_PATH
    env_val = os.environ.get(env_var, "").strip()
    if env_val:
        raw_root = Path(env_val).expanduser().resolve()
        if not raw_root.exists():
            raise BenchError(f"{env_var} points to non-existent path: {raw_root}")
        root = _validate_checkout_layout(raw_root, repo_kind)
        return _build_local_checkout_source(root)

    return None


# --- Typed Domain Contracts ----------------------------------------------------------


@dataclass(frozen=True)
class UpstreamToolSpec:
    name: str
    description: str
    parameters: dict[str, Any]
    openai_schema: dict[str, Any]
    mutates_state: bool
    requestor: Literal["assistant", "user"] = "assistant"
    source_filename: str | None = None
    source_code: str | None = None

    def to_dict(self, *, include_source: bool = False) -> dict[str, Any]:
        out: dict[str, Any] = {
            "name": self.name,
            "description": self.description,
            "parameters": copy.deepcopy(self.parameters),
            "openai_schema": copy.deepcopy(self.openai_schema),
            "mutates_state": self.mutates_state,
            "requestor": self.requestor,
        }
        if include_source and self.source_filename is not None:
            out["source_filename"] = self.source_filename
        if include_source and self.source_code is not None:
            out["source_code"] = self.source_code
        return out


@dataclass(frozen=True)
class UpstreamTaskSpec:
    task_id: str
    upstream_index: int
    split: TaskSplit
    user_id: str | None
    instruction: str
    domain: str
    gold_actions: tuple[dict[str, Any], ...]
    expected_outputs: tuple[str, ...]
    initial_state: dict[str, Any] | None = None
    env_assertions: tuple[dict[str, Any], ...] = ()
    nl_assertions: tuple[str, ...] = ()
    reward_basis: tuple[str, ...] = ()
    persona: str | None = None
    ticket: str | None = None

    def to_agent_visible_dict(self) -> dict[str, Any]:
        """Return strictly agent-visible task metadata ONLY (NO user-simulator script or ground truth)."""
        return {
            "task_id": self.task_id,
            "upstream_index": self.upstream_index,
            "split": self.split,
            "domain": self.domain,
        }

    def to_user_simulator_dict(self) -> dict[str, Any]:
        """Return user-simulator brief (``instruction``, ``persona``, ``ticket``, ``user_id``)."""
        return {
            "task_id": self.task_id,
            "domain": self.domain,
            "user_id": self.user_id,
            "instruction": self.instruction,
            "persona": self.persona,
            "ticket": self.ticket,
        }

    def to_verifier_dict(
        self,
        *,
        expected_db_hash: str | None = None,
        expected_user_db_hash: str | None = None,
        db_hash_algorithm: str = DB_HASH_ALGO_TAU_BENCH,
    ) -> dict[str, Any]:
        """Return held-out verifier ground truth (NEVER exposed to the agent)."""
        return {
            "task_id": self.task_id,
            "upstream_index": self.upstream_index,
            "split": self.split,
            "user_id": self.user_id,
            "domain": self.domain,
            "gold_actions": [copy.deepcopy(a) for a in self.gold_actions],
            "expected_outputs": list(self.expected_outputs),
            "initial_state": (
                copy.deepcopy(self.initial_state)
                if self.initial_state is not None
                else None
            ),
            "env_assertions": [copy.deepcopy(a) for a in self.env_assertions],
            "nl_assertions": list(self.nl_assertions),
            "reward_basis": list(self.reward_basis),
            "expected_db_hash": expected_db_hash,
            "expected_user_db_hash": expected_user_db_hash,
            "db_hash_algorithm": db_hash_algorithm,
        }


@dataclass(frozen=True)
class LoadedTauBenchDomain:
    benchmark_id: str
    domain: TauBenchDomain
    source: ResolvedUpstreamSource
    wiki: str
    rules: tuple[str, ...]
    initial_db: dict[str, Any]
    initial_db_hash: str
    tools: tuple[UpstreamToolSpec, ...]
    tool_handlers: dict[str, Callable[..., str]] = field(repr=False)
    terminate_tools: tuple[str, ...]
    tasks: tuple[UpstreamTaskSpec, ...]
    tasks_by_id: dict[str, UpstreamTaskSpec] = field(repr=False)
    split_counts: dict[str, int]
    task_aliases: dict[str, str] = field(default_factory=dict, repr=False)
    initial_db_raw_files: dict[str, bytes] = field(default_factory=dict, repr=False)


@dataclass(frozen=True)
class LoadedTau2Domain:
    benchmark_id: str
    domain: Tau2Domain
    source: ResolvedUpstreamSource
    policy: str
    initial_agent_db: dict[str, Any]
    initial_user_db: dict[str, Any] | None
    initial_agent_db_hash: str
    initial_user_db_hash: str | None
    agent_tools: tuple[UpstreamToolSpec, ...]
    user_tools: tuple[UpstreamToolSpec, ...]
    tasks: tuple[UpstreamTaskSpec, ...]
    tasks_by_id: dict[str, UpstreamTaskSpec] = field(repr=False)
    split_counts: dict[str, int]
    bundle_files: dict[str, bytes] = field(repr=False)
    env_factory: Callable[[], Any] = field(repr=False)
    base_task_ids: tuple[str, ...] = ()
    task_aliases: dict[str, str] = field(default_factory=dict, repr=False)
    full_total: int = 0
    tau2_models: dict[str, Any] = field(default_factory=dict, repr=False)


# --- Isolated tau-bench Loader (ZERO litellm / tau_bench.envs.user) ------------------


class _TauBenchToolBase(abc.ABC):
    @staticmethod
    def invoke(*args: Any, **kwargs: Any) -> str:
        raise NotImplementedError

    @staticmethod
    def get_info() -> dict[str, Any]:
        raise NotImplementedError


class _TauBenchActionShim:
    def __init__(
        self, name: str, kwargs: dict[str, Any] | None = None, **extra: Any
    ) -> None:
        self.name = str(name)
        self.kwargs = dict(kwargs or {})
        self.extra = extra


class _TauBenchTaskShim:
    def __init__(
        self,
        user_id: str,
        actions: Sequence[_TauBenchActionShim],
        instruction: str,
        outputs: Sequence[str] = (),
        **extra: Any,
    ) -> None:
        self.user_id = str(user_id)
        self.actions = list(actions)
        self.instruction = str(instruction)
        self.outputs = [str(x) for x in outputs]
        self.extra = extra


def _classify_tau_bench_mutates(tool_name: str) -> bool:
    if tool_name in _TAU_BENCH_NON_MUTATING_NAMES:
        return False
    if tool_name.startswith(_TAU_BENCH_NON_MUTATING_PREFIXES):
        return False
    if tool_name.startswith(_TAU_BENCH_MUTATING_PREFIXES):
        return True
    return True


def _load_python_module_from_file(
    module_name: str, file_path: Path
) -> types.ModuleType:
    spec = importlib.util.spec_from_file_location(module_name, str(file_path))
    if spec is None or spec.loader is None:
        raise BenchError(f"could not create import spec for {file_path}")
    module = types.ModuleType(module_name)
    module.__file__ = str(file_path)
    sys.modules[module_name] = module
    # Never write __pycache__/*.pyc into sealed benchmark world directories;
    # subsequent multi-task trials verify that no __pycache__ artifacts exist.
    prev_dont_write = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec.loader.exec_module(module)
    except Exception as exc:
        raise BenchError(f"failed to load upstream module {file_path}: {exc}") from exc
    finally:
        sys.dont_write_bytecode = prev_dont_write
    return module


def load_tau_bench_tools_from_dir(
    tools_dir: Path,
) -> tuple[tuple[UpstreamToolSpec, ...], dict[str, Callable[..., str]]]:
    """Load real ``tau-bench`` Tool classes from a directory with zero ``litellm`` imports."""
    if not tools_dir.is_dir():
        raise BenchError(f"tau-bench tools directory does not exist: {tools_dir}")

    tool_specs: list[UpstreamToolSpec] = []
    tool_handlers: dict[str, Callable[..., str]] = {}

    shim_keys = (
        "tau_bench",
        "tau_bench.envs",
        "tau_bench.envs.tool",
        "tau_bench.types",
    )
    loaded_temp_keys: list[str] = []

    with _IMPORT_LOCK:
        saved = {k: sys.modules.get(k) for k in shim_keys}
        try:
            pkg_root = types.ModuleType("tau_bench")
            pkg_root.__path__ = []  # type: ignore[attr-defined]
            pkg_envs = types.ModuleType("tau_bench.envs")
            pkg_envs.__path__ = []  # type: ignore[attr-defined]
            mod_tool = types.ModuleType("tau_bench.envs.tool")
            mod_tool.Tool = _TauBenchToolBase  # type: ignore[attr-defined]
            mod_types = types.ModuleType("tau_bench.types")
            mod_types.Action = _TauBenchActionShim  # type: ignore[attr-defined]
            mod_types.Task = _TauBenchTaskShim  # type: ignore[attr-defined]

            sys.modules["tau_bench"] = pkg_root
            sys.modules["tau_bench.envs"] = pkg_envs
            sys.modules["tau_bench.envs.tool"] = mod_tool
            sys.modules["tau_bench.types"] = mod_types

            for tool_file in sorted(tools_dir.glob("*.py")):
                if tool_file.name == "__init__.py":
                    continue
                mod_name = f"_alk_tau_tool_{tool_file.stem}_{abs(hash(str(tool_file)))}"
                loaded_temp_keys.append(mod_name)
                mod = _load_python_module_from_file(mod_name, tool_file)
                source_code = tool_file.read_text(encoding="utf-8")

                found_cls = None
                for obj in vars(mod).values():
                    if (
                        isinstance(obj, type)
                        and issubclass(obj, _TauBenchToolBase)
                        and obj is not _TauBenchToolBase
                    ):
                        found_cls = obj
                        break
                if found_cls is None:
                    raise BenchError(
                        f"no Tool subclass found in upstream tool file {tool_file}"
                    )

                info = found_cls.get_info()
                fn_info = info.get("function") or {}
                tool_name = str(fn_info.get("name") or tool_file.stem)
                description = str(fn_info.get("description") or "")
                parameters = copy.deepcopy(fn_info.get("parameters") or {})
                tool_specs.append(
                    UpstreamToolSpec(
                        name=tool_name,
                        description=description,
                        parameters=parameters,
                        openai_schema=copy.deepcopy(info),
                        mutates_state=_classify_tau_bench_mutates(tool_name),
                        requestor="assistant",
                        source_filename=tool_file.name,
                        source_code=source_code,
                    )
                )
                tool_handlers[tool_name] = found_cls.invoke
        finally:
            for k in loaded_temp_keys:
                sys.modules.pop(k, None)
            for k, prev in saved.items():
                if prev is None:
                    sys.modules.pop(k, None)
                else:
                    sys.modules[k] = prev

    return tuple(tool_specs), tool_handlers


def _load_tau_bench_task_file(
    task_file: Path,
    *,
    attr_candidates: Sequence[str],
    domain: TauBenchDomain,
    split: TaskSplit,
    id_prefix: str,
) -> list[UpstreamTaskSpec]:
    if not task_file.is_file():
        raise BenchError(f"upstream tau-bench task file not found: {task_file}")

    shim_keys = ("tau_bench", "tau_bench.types")
    mod_name = f"_alk_tau_tasks_{domain}_{split}_{abs(hash(str(task_file)))}"

    with _IMPORT_LOCK:
        saved = {k: sys.modules.get(k) for k in shim_keys}
        try:
            pkg_root = types.ModuleType("tau_bench")
            pkg_root.__path__ = []  # type: ignore[attr-defined]
            mod_types = types.ModuleType("tau_bench.types")
            mod_types.Action = _TauBenchActionShim  # type: ignore[attr-defined]
            mod_types.Task = _TauBenchTaskShim  # type: ignore[attr-defined]
            sys.modules["tau_bench"] = pkg_root
            sys.modules["tau_bench.types"] = mod_types

            mod = _load_python_module_from_file(mod_name, task_file)
            raw_tasks = None
            for attr in attr_candidates:
                if hasattr(mod, attr):
                    raw_tasks = getattr(mod, attr)
                    break
            if raw_tasks is None:
                raise BenchError(
                    f"task file {task_file} defines none of {attr_candidates}"
                )

            specs: list[UpstreamTaskSpec] = []
            for idx, task_obj in enumerate(raw_tasks):
                actions = tuple(
                    {
                        "name": str(act.name),
                        "kwargs": copy.deepcopy(dict(act.kwargs)),
                    }
                    for act in task_obj.actions
                )
                specs.append(
                    UpstreamTaskSpec(
                        task_id=f"{id_prefix}_{idx}",
                        upstream_index=idx,
                        split=split,
                        user_id=str(task_obj.user_id),
                        instruction=str(task_obj.instruction),
                        domain=domain,
                        gold_actions=actions,
                        expected_outputs=tuple(str(o) for o in task_obj.outputs),
                    )
                )
            return specs
        finally:
            sys.modules.pop(mod_name, None)
            for k, prev in saved.items():
                if prev is None:
                    sys.modules.pop(k, None)
                else:
                    sys.modules[k] = prev


def _load_tau_bench_rules(rules_file: Path) -> tuple[str, ...]:
    if not rules_file.is_file():
        return ()
    mod_name = f"_alk_tau_rules_{abs(hash(str(rules_file)))}"
    with _IMPORT_LOCK:
        try:
            mod = _load_python_module_from_file(mod_name, rules_file)
            rules = getattr(mod, "RULES", ())
            return tuple(str(r) for r in rules)
        finally:
            sys.modules.pop(mod_name, None)


def _coerce_resolved_source(
    source_or_path: ResolvedUpstreamSource | str | Path,
    repo_kind: RepoKind,
    *,
    domain: str | None = None,
) -> ResolvedUpstreamSource:
    if isinstance(source_or_path, ResolvedUpstreamSource):
        if source_or_path.repo_kind != repo_kind:
            raise BenchError(
                f"expected repo_kind={repo_kind!r}, got {source_or_path.repo_kind!r}"
            )
        return source_or_path
    raw = Path(source_or_path).expanduser().resolve()
    root = _validate_checkout_layout(raw, repo_kind)
    return ResolvedUpstreamSource(
        root_dir=root,
        source_mode=SOURCE_MODE_UPSTREAM_CHECKOUT,
        upstream_revision=_detect_git_revision(root),
        source_digest=_compute_directory_source_digest(root, repo_kind, domain=domain),
        repo_kind=repo_kind,
    )


_DOMAIN_CACHE_LOCK = threading.Lock()
_DOMAIN_BUNDLE_CACHE: dict[tuple[str, str, str, str], Any] = {}


def clear_upstream_domain_cache() -> None:
    """Clear the thread-safe in-memory cache of loaded upstream domain bundles."""
    with _DOMAIN_CACHE_LOCK:
        _DOMAIN_BUNDLE_CACHE.clear()


def load_upstream_tau_bench_domain(
    source_or_path: ResolvedUpstreamSource | str | Path,
    domain: TauBenchDomain,
) -> LoadedTauBenchDomain:
    """Load real upstream ``tau-bench`` retail or airline domain without ``litellm``."""
    if domain not in ("retail", "airline"):
        raise BenchError(
            f"unsupported tau-bench domain {domain!r}; expected 'retail' or 'airline'"
        )
    source = _coerce_resolved_source(source_or_path, "tau_bench")
    cache_key = ("tau_bench", domain, str(source.root_dir), source.source_digest)
    with _DOMAIN_CACHE_LOCK:
        cached = _DOMAIN_BUNDLE_CACHE.get(cache_key)
        if cached is not None:
            return cached
    env_dir = source.root_dir / "tau_bench" / "envs" / domain
    if not env_dir.is_dir():
        raise BenchError(f"upstream tau-bench domain directory not found: {env_dir}")

    wiki_file = env_dir / "wiki.md"
    if not wiki_file.is_file():
        raise BenchError(f"upstream tau-bench wiki.md not found: {wiki_file}")
    wiki = wiki_file.read_text(encoding="utf-8")
    rules = _load_tau_bench_rules(env_dir / "rules.py")

    data_dir = env_dir / "data"
    raw_db_files: dict[str, bytes] = {}
    task_aliases: dict[str, str] = {}

    if domain == "retail":
        db_keys = ("orders", "products", "users")
        initial_db: dict[str, Any] = {}
        for key in db_keys:
            raw_bytes = (data_dir / f"{key}.json").read_bytes()
            raw_db_files[f"{key}.json"] = raw_bytes
            initial_db[key] = json.loads(raw_bytes.decode("utf-8"))

        train_tasks = _load_tau_bench_task_file(
            env_dir / "tasks_train.py",
            attr_candidates=("TASKS_TRAIN", "TASKS"),
            domain="retail",
            split="train",
            id_prefix="retail_train",
        )
        dev_tasks = _load_tau_bench_task_file(
            env_dir / "tasks_dev.py",
            attr_candidates=("TASKS_DEV", "TASKS"),
            domain="retail",
            split="validation",
            id_prefix="retail_dev",
        )
        test_tasks = _load_tau_bench_task_file(
            env_dir / "tasks_test.py",
            attr_candidates=("TASKS_TEST", "TASKS"),
            domain="retail",
            split="test",
            id_prefix="retail_test",
        )
        for i, t in enumerate(train_tasks):
            task_aliases[f"retail-train-{i + 1}"] = t.task_id
        for i, t in enumerate(dev_tasks):
            task_aliases[f"retail-dev-{i + 1}"] = t.task_id
        for i, t in enumerate(test_tasks):
            task_aliases[f"retail-{i + 1}"] = t.task_id

        all_tasks = (*train_tasks, *dev_tasks, *test_tasks)
        split_counts = {
            "train": len(train_tasks),
            "validation": len(dev_tasks),
            "test": len(test_tasks),
        }
        benchmark_id = "tau-bench-retail"
    else:
        db_keys = ("flights", "reservations", "users")
        initial_db = {}
        for key in db_keys:
            raw_bytes = (data_dir / f"{key}.json").read_bytes()
            raw_db_files[f"{key}.json"] = raw_bytes
            initial_db[key] = json.loads(raw_bytes.decode("utf-8"))

        test_tasks = _load_tau_bench_task_file(
            env_dir / "tasks_test.py",
            attr_candidates=("TASKS", "TASKS_TEST"),
            domain="airline",
            split="test",
            id_prefix="airline_test",
        )
        for i, t in enumerate(test_tasks):
            task_aliases[f"airline-{i + 1}"] = t.task_id

        all_tasks = tuple(test_tasks)
        split_counts = {
            "train": 0,
            "validation": 0,
            "test": len(test_tasks),
        }
        benchmark_id = "tau-bench-airline"

    tools, tool_handlers = load_tau_bench_tools_from_dir(env_dir / "tools")
    initial_db_hash = compute_upstream_tau_bench_db_hash(initial_db)

    bundle = LoadedTauBenchDomain(
        benchmark_id=benchmark_id,
        domain=domain,
        source=source,
        wiki=wiki,
        rules=rules,
        initial_db=initial_db,
        initial_db_hash=initial_db_hash,
        tools=tools,
        tool_handlers=tool_handlers,
        terminate_tools=("transfer_to_human_agents",),
        tasks=all_tasks,
        tasks_by_id={t.task_id: t for t in all_tasks},
        split_counts=split_counts,
        task_aliases=task_aliases,
        initial_db_raw_files=raw_db_files,
    )
    with _DOMAIN_CACHE_LOCK:
        _DOMAIN_BUNDLE_CACHE[cache_key] = bundle
    return bundle


def load_tau_bench_upstream_env_class(
    source_root: str | Path,
    domain: TauBenchDomain,
) -> dict[str, Any]:
    """Load real upstream ``tau_bench.envs.base.Env`` + domain ``Tool`` classes without ``litellm``.

    Injects ONLY a lightweight deterministic ``tau_bench.envs.user`` stub so the real
    upstream ``tau_bench/types.py``, ``tau_bench/envs/tool.py``, ``tau_bench/envs/base.py``,
    and domain tool classes can be imported and executed directly for live parity checks.
    """
    root = Path(source_root).expanduser().resolve()
    base_file = root / "tau_bench" / "envs" / "base.py"
    types_file = root / "tau_bench" / "types.py"
    tool_file = root / "tau_bench" / "envs" / "tool.py"
    tools_dir = root / "tau_bench" / "envs" / domain / "tools"
    if not base_file.is_file() or not types_file.is_file() or not tool_file.is_file():
        raise BenchError(f"upstream tau-bench runtime files missing under {root}")
    if not tools_dir.is_dir():
        raise BenchError(f"upstream tau-bench tools dir missing: {tools_dir}")

    class _StubUserStrategy:
        LLM = "llm"

    class _StubUser:
        def reset(self, instruction: str | None = None) -> str:
            return str(instruction or "")

        def step(self, content: str) -> str:
            return ""

        def get_total_cost(self) -> float:
            return 0.0

    def _stub_load_user(**_kwargs: Any) -> _StubUser:
        return _StubUser()

    with _IMPORT_LOCK:
        saved_tau_modules = {
            k: v
            for k, v in sys.modules.items()
            if k == "tau_bench" or k.startswith("tau_bench.")
        }
        loaded_temp_keys: list[str] = []
        try:
            for k in list(saved_tau_modules.keys()):
                sys.modules.pop(k, None)

            pkg_root = types.ModuleType("tau_bench")
            pkg_root.__path__ = [str(root / "tau_bench")]  # type: ignore[attr-defined]
            pkg_root.__package__ = "tau_bench"
            pkg_envs = types.ModuleType("tau_bench.envs")
            pkg_envs.__path__ = [str(root / "tau_bench" / "envs")]  # type: ignore[attr-defined]
            pkg_envs.__package__ = "tau_bench.envs"

            user_stub = types.ModuleType("tau_bench.envs.user")
            user_stub.load_user = _stub_load_user  # type: ignore[attr-defined]
            user_stub.UserStrategy = _StubUserStrategy  # type: ignore[attr-defined]

            sys.modules["tau_bench"] = pkg_root
            sys.modules["tau_bench.envs"] = pkg_envs
            sys.modules["tau_bench.envs.user"] = user_stub

            types_mod = _load_python_module_from_file("tau_bench.types", types_file)
            tool_mod = _load_python_module_from_file("tau_bench.envs.tool", tool_file)
            base_mod = _load_python_module_from_file("tau_bench.envs.base", base_file)
            tool_base_cls = getattr(tool_mod, "Tool")

            tool_classes: list[type[Any]] = []
            for tf in sorted(tools_dir.glob("*.py")):
                if tf.name == "__init__.py":
                    continue
                mod_name = f"tau_bench.envs.{domain}.tools.{tf.stem}"
                loaded_temp_keys.append(mod_name)
                mod = _load_python_module_from_file(mod_name, tf)
                for attr_name in dir(mod):
                    obj = getattr(mod, attr_name)
                    if (
                        isinstance(obj, type)
                        and issubclass(obj, tool_base_cls)
                        and obj is not tool_base_cls
                        and getattr(obj, "__module__", "") == mod_name
                    ):
                        tool_classes.append(obj)

            return {
                "Env": getattr(base_mod, "Env"),
                "Action": getattr(types_mod, "Action"),
                "Task": getattr(types_mod, "Task"),
                "RESPOND_ACTION_NAME": getattr(types_mod, "RESPOND_ACTION_NAME"),
                "tool_classes": tuple(tool_classes),
                "terminate_tools": ("transfer_to_human_agents",),
            }
        except BenchError:
            raise
        except Exception as exc:
            raise BenchError(
                f"failed to load upstream tau-bench Env for {domain!r} from {root}: {exc}"
            ) from exc
        finally:
            for k in loaded_temp_keys:
                sys.modules.pop(k, None)
            for k in list(sys.modules.keys()):
                if k == "tau_bench" or k.startswith("tau_bench."):
                    sys.modules.pop(k, None)
            sys.modules.update(saved_tau_modules)


def compute_tau_bench_expected_db_hash(
    domain_bundle: LoadedTauBenchDomain,
    task: UpstreamTaskSpec,
) -> str:
    """Replay ``task.gold_actions`` on a fresh deep copy of ``initial_db`` and return exact upstream hash."""
    db = copy.deepcopy(domain_bundle.initial_db)
    terminate = set(domain_bundle.terminate_tools)
    for action in task.gold_actions:
        name = str(action.get("name") or "")
        if name == "respond" or name in terminate:
            continue
        handler = domain_bundle.tool_handlers.get(name)
        if handler is None:
            logger.warning(
                "gold action %r for task %r missing from tool_handlers",
                name,
                task.task_id,
            )
            continue
        kwargs = dict(action.get("kwargs") or {})
        try:
            handler(data=db, **kwargs)
        except Exception as exc:
            logger.warning(
                "gold action %s(%s) for task %r raised: %s",
                name,
                kwargs,
                task.task_id,
                exc,
            )
    return compute_upstream_tau_bench_db_hash(db)


# --- Isolated tau2-bench Shims & Loader ----------------------------------------------


def _build_loguru_shim() -> types.ModuleType:
    mod = types.ModuleType("loguru")
    std_logger = logging.getLogger("fi.alk.bench.tau2_shim")

    class _ShimLogger:
        def debug(self, msg: Any, *args: Any, **kwargs: Any) -> None:
            std_logger.debug("%s", msg)

        def info(self, msg: Any, *args: Any, **kwargs: Any) -> None:
            std_logger.info("%s", msg)

        def warning(self, msg: Any, *args: Any, **kwargs: Any) -> None:
            std_logger.warning("%s", msg)

        def error(self, msg: Any, *args: Any, **kwargs: Any) -> None:
            std_logger.error("%s", msg)

        def critical(self, msg: Any, *args: Any, **kwargs: Any) -> None:
            std_logger.critical("%s", msg)

        def exception(self, msg: Any, *args: Any, **kwargs: Any) -> None:
            std_logger.exception("%s", msg)

        def trace(self, msg: Any, *args: Any, **kwargs: Any) -> None:
            std_logger.debug("%s", msg)

        def success(self, msg: Any, *args: Any, **kwargs: Any) -> None:
            std_logger.info("%s", msg)

        def add(self, *args: Any, **kwargs: Any) -> int:
            return 0

        def remove(self, *args: Any, **kwargs: Any) -> None:
            return None

        def bind(self, **kwargs: Any) -> "_ShimLogger":
            return self

    mod.logger = _ShimLogger()  # type: ignore[attr-defined]
    return mod


def _parse_toml_fallback(text: str) -> dict[str, Any]:
    if tomllib is not None:
        return tomllib.loads(text)
    raise BenchError("Parsing TOML requires tomllib or tomli when 'toml' is absent")


def _build_toml_shim() -> types.ModuleType:
    mod = types.ModuleType("toml")

    def loads(s: str, **kwargs: Any) -> dict[str, Any]:
        return _parse_toml_fallback(s)

    def load(fp: Any, **kwargs: Any) -> dict[str, Any]:
        if isinstance(fp, (str, Path)):
            raw = Path(fp).read_text(encoding="utf-8")
        else:
            content = fp.read()
            raw = (
                content.decode("utf-8") if isinstance(content, bytes) else str(content)
            )
        return _parse_toml_fallback(raw)

    def dumps(data: Mapping[str, Any], **kwargs: Any) -> str:
        return json.dumps(data, indent=2, default=str)

    def dump(data: Mapping[str, Any], fp: Any, **kwargs: Any) -> str:
        text = dumps(data, **kwargs)
        fp.write(text)
        return text

    mod.loads = loads  # type: ignore[attr-defined]
    mod.load = load  # type: ignore[attr-defined]
    mod.dumps = dumps  # type: ignore[attr-defined]
    mod.dump = dump  # type: ignore[attr-defined]
    return mod


def _build_dotenv_shim() -> types.ModuleType:
    mod = types.ModuleType("dotenv")

    def load_dotenv(*args: Any, **kwargs: Any) -> bool:
        return False

    mod.load_dotenv = load_dotenv  # type: ignore[attr-defined]
    return mod


def _build_yaml_shim() -> types.ModuleType:
    mod = types.ModuleType("yaml")

    class SafeLoader:
        pass

    def load(fp: Any, Loader: Any = None, **kwargs: Any) -> Any:  # noqa: N803
        raw = fp.read() if hasattr(fp, "read") else str(fp)
        return json.loads(raw)

    def dump(data: Any, fp: Any = None, **kwargs: Any) -> str:
        text = json.dumps(data, indent=2, default=str)
        if fp is not None:
            fp.write(text)
        return text

    mod.SafeLoader = SafeLoader  # type: ignore[attr-defined]
    mod.load = load  # type: ignore[attr-defined]
    mod.safe_load = load  # type: ignore[attr-defined]
    mod.dump = dump  # type: ignore[attr-defined]
    return mod


def _build_deepdiff_shim() -> types.ModuleType:
    mod = types.ModuleType("deepdiff")

    class DeepDiff(dict):
        def __init__(self, t1: Any, t2: Any, **kwargs: Any) -> None:
            super().__init__()
            if t1 != t2:
                self["values_changed"] = {"old_value": t1, "new_value": t2}

    mod.DeepDiff = DeepDiff  # type: ignore[attr-defined]
    return mod


def _build_addict_shim() -> types.ModuleType:
    mod = types.ModuleType("addict")

    class Dict(dict):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__()
            raw = dict(*args, **kwargs)
            for k, v in raw.items():
                super().__setitem__(k, self._wrap(v))

        @classmethod
        def _wrap(cls, value: Any) -> Any:
            if isinstance(value, dict) and not isinstance(value, cls):
                return cls(value)
            if isinstance(value, list):
                return [cls._wrap(item) for item in value]
            return value

        def update(self, *args: Any, **kwargs: Any) -> None:
            other = dict(*args, **kwargs)
            for k, v in other.items():
                existing = self.get(k)
                if isinstance(existing, Dict) and isinstance(v, dict):
                    existing.update(v)
                else:
                    super().__setitem__(k, self._wrap(v))

        def to_dict(self) -> dict[str, Any]:
            def _unwrap(val: Any) -> Any:
                if isinstance(val, Dict):
                    return {k: _unwrap(v) for k, v in val.items()}
                if isinstance(val, list):
                    return [_unwrap(item) for item in val]
                return val

            return _unwrap(self)

    mod.Dict = Dict  # type: ignore[attr-defined]
    return mod


def _build_docstring_parser_shim() -> types.ModuleType:
    mod = types.ModuleType("docstring_parser")

    @dataclass
    class _DocParam:
        arg_name: str
        description: str | None = None
        type_name: str | None = None

    @dataclass
    class _DocReturn:
        description: str | None = None
        type_name: str | None = None

    @dataclass
    class _DocRaise:
        type_name: str | None = None
        description: str | None = None

    @dataclass
    class _ParsedDoc:
        short_description: str | None = None
        long_description: str | None = None
        params: list[_DocParam] = field(default_factory=list)
        returns: _DocReturn | None = None
        raises: list[_DocRaise] = field(default_factory=list)
        examples: list[str] = field(default_factory=list)

    section_headers = {
        "args:": "args",
        "arguments:": "args",
        "parameters:": "args",
        "returns:": "returns",
        "return:": "returns",
        "raises:": "raises",
        "examples:": "examples",
        "example:": "examples",
    }

    def parse(text: str) -> _ParsedDoc:
        if not text or not text.strip():
            return _ParsedDoc()
        lines = [line.rstrip() for line in text.strip().splitlines()]
        section = "desc"
        desc_lines: list[str] = []
        params: list[_DocParam] = []
        returns_lines: list[str] = []
        raises: list[_DocRaise] = []
        examples: list[str] = []
        current_param: _DocParam | None = None
        current_raise: _DocRaise | None = None

        for raw_line in lines:
            stripped = raw_line.strip()
            lower = stripped.lower()
            if lower in section_headers:
                section = section_headers[lower]
                current_param = None
                current_raise = None
                continue

            if section == "desc":
                desc_lines.append(stripped)
            elif section == "args":
                if not stripped:
                    continue
                m = re.match(
                    r"^([A-Za-z_][A-Za-z0-9_]*)\s*(?:\(([^)]+)\))?\s*:\s*(.*)$",
                    stripped,
                )
                if m:
                    current_param = _DocParam(
                        arg_name=m.group(1),
                        type_name=m.group(2).strip() if m.group(2) else None,
                        description=m.group(3).strip() or None,
                    )
                    params.append(current_param)
                elif current_param is not None:
                    current_param.description = (
                        f"{current_param.description} {stripped}".strip()
                        if current_param.description
                        else stripped
                    )
            elif section == "returns":
                if stripped:
                    returns_lines.append(stripped)
            elif section == "raises":
                if not stripped:
                    continue
                m = re.match(r"^([A-Za-z_][A-Za-z0-9_.]*)\s*:\s*(.*)$", stripped)
                if m:
                    current_raise = _DocRaise(
                        type_name=m.group(1),
                        description=m.group(2).strip() or None,
                    )
                    raises.append(current_raise)
                elif current_raise is not None:
                    current_raise.description = (
                        f"{current_raise.description} {stripped}".strip()
                        if current_raise.description
                        else stripped
                    )
            elif section == "examples":
                if stripped:
                    examples.append(stripped)

        paragraphs: list[str] = []
        buf: list[str] = []
        for line in desc_lines:
            if not line:
                if buf:
                    paragraphs.append(" ".join(buf))
                    buf = []
            else:
                buf.append(line)
        if buf:
            paragraphs.append(" ".join(buf))

        short_desc = paragraphs[0] if paragraphs else None
        long_desc = "\n\n".join(paragraphs[1:]) if len(paragraphs) > 1 else None
        returns_obj = (
            _DocReturn(description=" ".join(returns_lines)) if returns_lines else None
        )
        return _ParsedDoc(
            short_description=short_desc,
            long_description=long_desc,
            params=params,
            returns=returns_obj,
            raises=raises,
            examples=examples,
        )

    mod.parse = parse  # type: ignore[attr-defined]
    return mod


def _build_tau2_simulation_eval_stub() -> types.ModuleType:
    """Minimal Pydantic data-model stub for ``tau2.data_model.simulation`` evaluator models.

    Avoids importing ``pandas`` and ``elevenlabs`` when loading real upstream
    ``tau2.evaluator.{evaluator_env,evaluator_action,evaluator_communicate}``.
    """
    mod = types.ModuleType("tau2.data_model.simulation")

    class DBCheck(BaseModel):
        db_match: bool
        db_reward: float

    class EnvAssertionCheck(BaseModel):
        env_assertion: Any
        met: bool
        reward: float

    class ActionCheck(BaseModel):
        action: Any
        action_match: bool
        action_reward: float
        tool_type: Any = None

    class CommunicateCheck(BaseModel):
        info: str
        met: bool
        justification: str = ""

    class NLAssertionCheck(BaseModel):
        nl_assertion: str
        met: bool
        justification: str = ""

    class RewardInfo(BaseModel):
        reward: float
        db_check: DBCheck | None = None
        env_assertions: list[EnvAssertionCheck] | None = None
        action_checks: list[ActionCheck] | None = None
        nl_assertions: list[NLAssertionCheck] | None = None
        communicate_checks: list[CommunicateCheck] | None = None
        reward_basis: list[Any] | None = None
        reward_breakdown: dict[Any, float] | None = None
        info: dict[str, Any] | None = Field(default=None)

    mod.DBCheck = DBCheck  # type: ignore[attr-defined]
    mod.EnvAssertionCheck = EnvAssertionCheck  # type: ignore[attr-defined]
    mod.ActionCheck = ActionCheck  # type: ignore[attr-defined]
    mod.CommunicateCheck = CommunicateCheck  # type: ignore[attr-defined]
    mod.NLAssertionCheck = NLAssertionCheck  # type: ignore[attr-defined]
    mod.RewardInfo = RewardInfo  # type: ignore[attr-defined]
    return mod


def _build_tau2_knowledge_grep_pkg(src_root: Path) -> types.ModuleType:
    """Minimal pure-Python ``tau2.knowledge`` package registering ONLY ``grep`` (zero numpy/bm25/openai)."""
    pkg = types.ModuleType("tau2.knowledge")
    pkg.__path__ = [str(src_root / "tau2" / "knowledge")]  # type: ignore[attr-defined]
    pkg.__package__ = "tau2.knowledge"

    registered = False

    def _ensure_registered() -> None:
        nonlocal registered
        if registered:
            return
        importlib.import_module("tau2.knowledge.retrievers.grep_retriever")
        registered = True

    pkg._ensure_registered = _ensure_registered  # type: ignore[attr-defined]
    return pkg


def _build_tau2_embeddings_cache_shim() -> types.ModuleType:
    """Pure-Python ``tau2.knowledge.embeddings_cache`` doc-cache shim (zero numpy dependency)."""
    mod = types.ModuleType("tau2.knowledge.embeddings_cache")
    docs_holder: list[list[dict[str, Any]] | None] = [None]

    def get_cached_docs() -> list[dict[str, Any]] | None:
        return docs_holder[0]

    def set_cached_docs(docs: list[dict[str, Any]]) -> None:
        docs_holder[0] = docs

    def clear_cached_docs() -> None:
        docs_holder[0] = None

    mod.get_cached_docs = get_cached_docs  # type: ignore[attr-defined]
    mod.set_cached_docs = set_cached_docs  # type: ignore[attr-defined]
    mod.clear_cached_docs = clear_cached_docs  # type: ignore[attr-defined]
    return mod


def _load_tau2_runtime_handles(
    src_root: Path,
    data_root: Path,
    domain: Tau2Domain,
    *,
    include_evaluators: bool = False,
) -> dict[str, Any]:
    """Load real upstream ``tau2`` domain environment (and optional evaluators) in isolation."""
    if not (src_root / "tau2").is_dir():
        raise BenchError(f"tau2 src root missing tau2 package: {src_root}")
    if not (data_root / "tau2" / "domains" / domain).is_dir():
        raise BenchError(f"tau2 data root missing domain {domain!r}: {data_root}")

    optional_shims: dict[str, Callable[[], types.ModuleType]] = {
        "loguru": _build_loguru_shim,
        "toml": _build_toml_shim,
        "dotenv": _build_dotenv_shim,
        "deepdiff": _build_deepdiff_shim,
        "addict": _build_addict_shim,
        "docstring_parser": _build_docstring_parser_shim,
        "yaml": _build_yaml_shim,
    }

    with _IMPORT_LOCK:
        src_root_str = str(src_root)
        inserted_src_root = False
        saved_env_data_dir = os.environ.get("TAU2_DATA_DIR")
        saved_dont_write_bytecode = sys.dont_write_bytecode
        saved_tau2_modules = {
            k: v for k, v in sys.modules.items() if k == "tau2" or k.startswith("tau2.")
        }
        injected_shims: list[str] = []

        try:
            sys.dont_write_bytecode = True
            for k in list(saved_tau2_modules.keys()):
                sys.modules.pop(k, None)

            for dep_name, builder in optional_shims.items():
                if dep_name not in sys.modules:
                    try:
                        found = importlib.util.find_spec(dep_name) is not None
                    except (ImportError, ValueError):
                        found = False
                    if not found:
                        sys.modules[dep_name] = builder()
                        injected_shims.append(dep_name)

            os.environ["TAU2_DATA_DIR"] = str(data_root)
            sys.path.insert(0, src_root_str)
            inserted_src_root = True

            pkg_list: list[tuple[str, str]] = [
                ("tau2", "tau2"),
                ("tau2.data_model", "tau2/data_model"),
                ("tau2.environment", "tau2/environment"),
                ("tau2.domains", "tau2/domains"),
            ]
            if include_evaluators:
                pkg_list.append(("tau2.evaluator", "tau2/evaluator"))
            if domain == "banking_knowledge":
                pkg_list.append(
                    ("tau2.knowledge.retrievers", "tau2/knowledge/retrievers")
                )

            for pkg_name, pkg_rel in pkg_list:
                pkg_dir = src_root / pkg_rel
                pkg = types.ModuleType(pkg_name)
                pkg.__path__ = [str(pkg_dir)]  # type: ignore[attr-defined]
                pkg.__package__ = pkg_name
                sys.modules[pkg_name] = pkg

            if domain == "banking_knowledge":
                # Pure-Python grep_only knowledge package + doc cache (zero numpy/openai/bm25)
                sys.modules["tau2.knowledge"] = _build_tau2_knowledge_grep_pkg(src_root)
                sys.modules["tau2.knowledge.embeddings_cache"] = (
                    _build_tau2_embeddings_cache_shim()
                )

            env_module = importlib.import_module(f"tau2.domains.{domain}.environment")
            tasks_module = importlib.import_module("tau2.data_model.tasks")
            msg_module = importlib.import_module("tau2.data_model.message")

            get_environment = getattr(env_module, "get_environment")
            if domain == "banking_knowledge":
                proto_env = get_environment(retrieval_variant="grep_only")
                bk_tools_cls = type(proto_env.tools)
                bk_user_tools_cls = type(proto_env.user_tools)
                bk_env_cls = type(proto_env)
                bk_grep_pipeline = proto_env.tools._grep_pipeline
                bk_policy = str(proto_env.get_policy())

                def _env_factory(**kwargs: Any) -> Any:
                    fresh_db = copy.deepcopy(proto_env.tools.db)
                    fresh_tools = bk_tools_cls(fresh_db, bk_grep_pipeline)
                    if hasattr(fresh_tools, "set_read_log_allowlist"):
                        fresh_tools.set_read_log_allowlist(
                            kwargs.get("read_log_allowlist")
                        )
                    fresh_user_tools = bk_user_tools_cls(fresh_db)
                    return bk_env_cls(
                        domain_name="banking_knowledge",
                        policy=bk_policy,
                        tools=fresh_tools,
                        user_tools=fresh_user_tools,
                    )
            else:
                proto_env = get_environment()

                def _env_factory(**kwargs: Any) -> Any:
                    solo_mode = bool(kwargs.get("solo_mode", False))
                    if domain == "telecom":
                        return get_environment(
                            db=copy.deepcopy(proto_env.tools.db),
                            user_db=copy.deepcopy(proto_env.user_tools.db),
                            solo_mode=solo_mode,
                        )
                    return get_environment(
                        db=copy.deepcopy(proto_env.tools.db),
                        solo_mode=solo_mode,
                    )

            result: dict[str, Any] = {
                "proto_env": proto_env,
                "env_factory": _env_factory,
                "Action": getattr(tasks_module, "Action"),
                "Task": getattr(tasks_module, "Task"),
                "RewardType": getattr(tasks_module, "RewardType"),
                "EnvFunctionCall": getattr(tasks_module, "EnvFunctionCall"),
                "EnvAssertion": getattr(tasks_module, "EnvAssertion"),
                "InitializationData": getattr(tasks_module, "InitializationData"),
                "ToolCall": getattr(msg_module, "ToolCall"),
                "AssistantMessage": getattr(msg_module, "AssistantMessage"),
                "UserMessage": getattr(msg_module, "UserMessage"),
                "ToolMessage": getattr(msg_module, "ToolMessage"),
                "SystemMessage": getattr(msg_module, "SystemMessage"),
            }

            if include_evaluators:
                # Inject lightweight simulation model stub so pandas/elevenlabs are never needed
                sys.modules["tau2.data_model.simulation"] = (
                    _build_tau2_simulation_eval_stub()
                )
                ev_env_mod = importlib.import_module("tau2.evaluator.evaluator_env")
                ev_act_mod = importlib.import_module("tau2.evaluator.evaluator_action")
                ev_com_mod = importlib.import_module(
                    "tau2.evaluator.evaluator_communicate"
                )
                result["EnvironmentEvaluator"] = getattr(
                    ev_env_mod, "EnvironmentEvaluator"
                )
                result["ActionEvaluator"] = getattr(ev_act_mod, "ActionEvaluator")
                result["CommunicateEvaluator"] = getattr(
                    ev_com_mod, "CommunicateEvaluator"
                )
                result["get_tasks"] = getattr(env_module, "get_tasks", None)

            return result
        except BenchError:
            raise
        except Exception as exc:
            raise BenchError(
                f"failed to load upstream tau2 domain {domain!r} from {src_root}: {exc}"
            ) from exc
        finally:
            sys.dont_write_bytecode = saved_dont_write_bytecode
            if inserted_src_root:
                try:
                    sys.path.remove(src_root_str)
                except ValueError:
                    pass
            if saved_env_data_dir is None:
                os.environ.pop("TAU2_DATA_DIR", None)
            else:
                os.environ["TAU2_DATA_DIR"] = saved_env_data_dir
            for k in list(sys.modules.keys()):
                if k == "tau2" or k.startswith("tau2."):
                    sys.modules.pop(k, None)
            sys.modules.update(saved_tau2_modules)
            for dep_name in injected_shims:
                sys.modules.pop(dep_name, None)


def load_tau2_env_factory_from_bundle(
    bundle_root: str | Path,
    domain: Tau2Domain,
) -> dict[str, Any]:
    """Boot a real ``tau2`` environment factory from a self-contained sealed bundle directory."""
    root = Path(bundle_root).expanduser().resolve()
    return _load_tau2_runtime_handles(root / "src", root / "data", domain)


def load_upstream_tau2_evaluators(
    source_or_path: ResolvedUpstreamSource | str | Path,
    domain: Tau2Domain = "telecom",
) -> dict[str, Any]:
    """Load real upstream ``tau2`` evaluator classes (``EnvironmentEvaluator``, ``ActionEvaluator``, ``CommunicateEvaluator``)."""
    source = _coerce_resolved_source(source_or_path, "tau2_bench", domain=domain)
    return _load_tau2_runtime_handles(
        source.root_dir / "src",
        source.root_dir / "data",
        domain,
        include_evaluators=True,
    )


def _format_tau2_instruction(
    raw_task: Mapping[str, Any],
) -> tuple[str, str | None, str | None]:
    user_scenario = raw_task.get("user_scenario") or {}
    persona = user_scenario.get("persona")
    ticket = raw_task.get("ticket")
    instructions = user_scenario.get("instructions")
    if isinstance(instructions, str):
        instruction_text = instructions
    elif isinstance(instructions, Mapping):
        parts: list[str] = []
        if instructions.get("reason_for_call"):
            parts.append(f"Reason for call: {instructions['reason_for_call']}")
        if instructions.get("known_info"):
            parts.append(f"Known info: {instructions['known_info']}")
        if instructions.get("task_instructions"):
            parts.append(f"Task instructions: {instructions['task_instructions']}")
        instruction_text = "\n\n".join(parts)
    else:
        instruction_text = str(ticket or "")
    return (
        instruction_text,
        str(persona) if persona is not None else None,
        str(ticket) if ticket is not None else None,
    )


def _extract_tau2_tool_specs(
    toolkit: Any,
    requestor: Literal["assistant", "user"],
) -> tuple[UpstreamToolSpec, ...]:
    if toolkit is None:
        return ()
    specs: list[UpstreamToolSpec] = []
    tools_map = toolkit.get_tools()
    for name in sorted(tools_map.keys()):
        tool_obj = tools_map[name]
        schema = copy.deepcopy(tool_obj.openai_schema)
        fn = schema.get("function") or {}
        mutates_fn = getattr(toolkit, "tool_mutates_state", None)
        mutates = bool(mutates_fn(name)) if callable(mutates_fn) else True
        specs.append(
            UpstreamToolSpec(
                name=name,
                description=str(fn.get("description") or tool_obj.short_desc or ""),
                parameters=copy.deepcopy(fn.get("parameters") or {}),
                openai_schema=schema,
                mutates_state=mutates,
                requestor=requestor,
            )
        )
    return tuple(specs)


def _collect_tau2_bundle_files(root_dir: Path, domain: Tau2Domain) -> dict[str, bytes]:
    """Capture minimal self-contained Python + world data files for sealed ``tau2`` releases."""
    files: dict[str, bytes] = {}
    src_base = root_dir / "src"
    for rel in (*_TAU2_CORE_SRC_FILES, *_TAU2_DOMAIN_SRC_FILES[domain]):
        p = src_base / rel
        if not p.is_file():
            raise BenchError(f"missing required tau2 source file for bundle: {p}")
        files[f"src/{rel}"] = p.read_bytes()

    for stub in (
        "src/tau2/__init__.py",
        "src/tau2/data_model/__init__.py",
        "src/tau2/environment/__init__.py",
        "src/tau2/domains/__init__.py",
    ):
        files.setdefault(stub, b"")

    for rel in _TAU2_DOMAIN_WORLD_DATA_FILES[domain]:
        p = root_dir / rel
        if p.is_file():
            files[rel] = p.read_bytes()

    for rel_dir in _TAU2_DOMAIN_WORLD_DATA_DIRS.get(domain, ()):
        dir_path = root_dir / rel_dir
        if not dir_path.is_dir():
            raise BenchError(f"missing required tau2 world data directory: {dir_path}")
        for child in sorted(dir_path.rglob("*")):
            if child.is_symlink() or not child.is_file():
                continue
            if "__pycache__" in child.parts or child.suffix.lower() in {".pyc", ".pyo"}:
                continue
            rel_posix = child.relative_to(root_dir).as_posix()
            files[rel_posix] = child.read_bytes()
    return files


def load_upstream_tau2_domain(
    source_or_path: ResolvedUpstreamSource | str | Path,
    domain: Tau2Domain = "telecom",
) -> LoadedTau2Domain:
    """Load real upstream ``tau2-bench`` domain (telecom/retail/airline/banking_knowledge) without ``litellm``."""
    if domain not in ("telecom", "retail", "airline", "banking_knowledge"):
        raise BenchError(
            f"unsupported tau2-bench domain {domain!r}; expected 'telecom', 'retail', "
            "'airline', or 'banking_knowledge'"
        )
    source = _coerce_resolved_source(source_or_path, "tau2_bench", domain=domain)
    cache_key = ("tau2_bench", domain, str(source.root_dir), source.source_digest)
    with _DOMAIN_CACHE_LOCK:
        cached = _DOMAIN_BUNDLE_CACHE.get(cache_key)
        if cached is not None:
            return cached
    data_dir = source.root_dir / "data" / "tau2" / "domains" / domain
    tasks_file = data_dir / "tasks.json"
    splits_file = data_dir / "split_tasks.json"
    if not tasks_file.is_file():
        raise BenchError(f"upstream tau2 tasks.json not found: {tasks_file}")

    raw_tasks_payload = json.loads(tasks_file.read_text(encoding="utf-8"))
    if isinstance(raw_tasks_payload, Mapping) and "tasks" in raw_tasks_payload:
        raw_tasks_list = list(raw_tasks_payload["tasks"])
    elif isinstance(raw_tasks_payload, list):
        raw_tasks_list = raw_tasks_payload
    else:
        raise BenchError(f"unexpected tasks.json structure in {tasks_file}")

    raw_splits: dict[str, list[str]] = {}
    if splits_file.is_file():
        raw_splits = json.loads(splits_file.read_text(encoding="utf-8"))

    train_id_set = set(raw_splits.get("train") or ())
    dev_id_set = set(raw_splits.get("dev") or raw_splits.get("validation") or ())
    test_id_set = set(raw_splits.get("test") or ())
    base_ids_ordered = tuple(str(tid) for tid in (raw_splits.get("base") or ()))

    handles = _load_tau2_runtime_handles(
        source.root_dir / "src",
        source.root_dir / "data",
        domain,
    )
    proto_env = handles["proto_env"]
    env_factory = handles["env_factory"]
    tau2_models = {
        "Task": handles["Task"],
        "RewardType": handles["RewardType"],
        "EnvFunctionCall": handles["EnvFunctionCall"],
        "EnvAssertion": handles["EnvAssertion"],
        "InitializationData": handles["InitializationData"],
        "ToolCall": handles["ToolCall"],
        "AssistantMessage": handles["AssistantMessage"],
        "UserMessage": handles["UserMessage"],
        "ToolMessage": handles["ToolMessage"],
        "SystemMessage": handles["SystemMessage"],
    }

    agent_tools = _extract_tau2_tool_specs(proto_env.tools, "assistant")
    user_tools = _extract_tau2_tool_specs(proto_env.user_tools, "user")

    initial_agent_db = proto_env.tools.db.model_dump()
    initial_agent_db_hash = proto_env.get_db_hash()
    initial_user_db = (
        proto_env.user_tools.db.model_dump()
        if proto_env.user_tools is not None
        else None
    )
    initial_user_db_hash = proto_env.get_user_db_hash()

    parsed_tasks: list[UpstreamTaskSpec] = []
    split_counts = {"train": 0, "validation": 0, "test": 0}
    has_explicit_splits = bool(train_id_set or dev_id_set or test_id_set)

    for idx, raw in enumerate(raw_tasks_list):
        tid = str(raw["id"])
        if tid in train_id_set:
            split: TaskSplit = "train"
            split_counts["train"] += 1
        elif tid in dev_id_set:
            split = "validation"
            split_counts["validation"] += 1
        elif tid in test_id_set:
            split = "test"
            split_counts["test"] += 1
        elif not has_explicit_splits:
            split = "test"
            split_counts["test"] += 1
        else:
            split = "full_extra"

        instruction, persona, ticket = _format_tau2_instruction(raw)
        ec = raw.get("evaluation_criteria") or {}
        raw_actions = ec.get("actions") or []
        gold_actions = tuple(
            {
                "action_id": str(act.get("action_id") or f"action_{i}"),
                "requestor": str(act.get("requestor") or "assistant"),
                "name": str(act["name"]),
                "arguments": copy.deepcopy(dict(act.get("arguments") or {})),
                "compare_args": (
                    list(act["compare_args"])
                    if act.get("compare_args") is not None
                    else None
                ),
            }
            for i, act in enumerate(raw_actions)
        )
        env_assertions = tuple(
            copy.deepcopy(dict(a)) for a in (ec.get("env_assertions") or ())
        )
        nl_assertions = tuple(str(a) for a in (ec.get("nl_assertions") or ()))
        expected_outputs = tuple(str(c) for c in (ec.get("communicate_info") or ()))
        raw_basis = ec.get("reward_basis")
        reward_basis = (
            tuple(str(r) for r in raw_basis)
            if raw_basis is not None and len(raw_basis) > 0
            else ("DB", "COMMUNICATE")
        )
        initial_state = (
            copy.deepcopy(dict(raw["initial_state"]))
            if raw.get("initial_state") is not None
            else None
        )

        parsed_tasks.append(
            UpstreamTaskSpec(
                task_id=tid,
                upstream_index=idx,
                split=split,
                user_id=None,
                instruction=instruction,
                domain=domain,
                gold_actions=gold_actions,
                expected_outputs=expected_outputs,
                initial_state=initial_state,
                env_assertions=env_assertions,
                nl_assertions=nl_assertions,
                reward_basis=reward_basis,
                persona=persona,
                ticket=ticket,
            )
        )

    tasks_by_id = {t.task_id: t for t in parsed_tasks}
    effective_base_ids = (
        tuple(tid for tid in base_ids_ordered if tid in tasks_by_id)
        if base_ids_ordered
        else tuple(t.task_id for t in parsed_tasks if t.split != "full_extra")
    )
    task_aliases = {
        f"{domain}-{i + 1}": tid for i, tid in enumerate(effective_base_ids)
    }
    if "_" in domain:
        hyphen_domain = domain.replace("_", "-")
        for i, tid in enumerate(effective_base_ids):
            task_aliases[f"{hyphen_domain}-{i + 1}"] = tid

    bundle_files = _collect_tau2_bundle_files(source.root_dir, domain)
    benchmark_id = (
        "tau2-bench"
        if domain == "telecom"
        else f"tau2-bench-{domain.replace('_', '-')}"
    )

    bundle = LoadedTau2Domain(
        benchmark_id=benchmark_id,
        domain=domain,
        source=source,
        policy=str(proto_env.get_policy()),
        initial_agent_db=initial_agent_db,
        initial_user_db=initial_user_db,
        initial_agent_db_hash=str(initial_agent_db_hash),
        initial_user_db_hash=(
            str(initial_user_db_hash) if initial_user_db_hash is not None else None
        ),
        agent_tools=agent_tools,
        user_tools=user_tools,
        tasks=tuple(parsed_tasks),
        tasks_by_id=tasks_by_id,
        split_counts=split_counts,
        bundle_files=bundle_files,
        env_factory=env_factory,
        base_task_ids=effective_base_ids,
        task_aliases=task_aliases,
        full_total=len(parsed_tasks),
        tau2_models=tau2_models,
    )
    with _DOMAIN_CACHE_LOCK:
        _DOMAIN_BUNDLE_CACHE[cache_key] = bundle
    return bundle


__all__ = [
    "ALLOWED_PINNED_ARCHIVE_HOSTS",
    "DB_HASH_ALGO_CANONICAL_JSON",
    "DB_HASH_ALGO_TAU2",
    "DB_HASH_ALGO_TAU_BENCH",
    "ENV_TAU2_BENCH_PATH",
    "ENV_TAU_BENCH_PATH",
    "MAX_ARCHIVE_DOWNLOAD_BYTES",
    "MAX_ARCHIVE_MEMBERS",
    "MAX_ARCHIVE_TOTAL_BYTES",
    "SOURCE_MODE_BUNDLED_FIXTURES",
    "SOURCE_MODE_PINNED_ARCHIVE",
    "SOURCE_MODE_UPSTREAM_CHECKOUT",
    "LoadedTau2Domain",
    "LoadedTauBenchDomain",
    "RepoKind",
    "ResolvedUpstreamSource",
    "TaskSplit",
    "Tau2Domain",
    "TauBenchDomain",
    "UpstreamTaskSpec",
    "UpstreamToolSpec",
    "clear_upstream_domain_cache",
    "compute_db_hash_by_algorithm",
    "compute_tau2_db_hash",
    "compute_tau_bench_expected_db_hash",
    "compute_upstream_tau_bench_db_hash",
    "derive_banking_read_log_allowlist",
    "load_tau2_env_factory_from_bundle",
    "load_tau_bench_tools_from_dir",
    "load_tau_bench_upstream_env_class",
    "load_upstream_tau2_domain",
    "load_upstream_tau2_evaluators",
    "load_upstream_tau_bench_domain",
    "resolve_upstream_tau_source",
    "safe_extract_tar_gz",
    "safe_extract_zip",
    "tau_bench_to_hashable",
]
