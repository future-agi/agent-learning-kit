"""Reproducible sealing, unpacking, and three-way archive isolation for τ-bench & τ²-bench worlds.

Archive boundary contract:
- ``environment_release.tar.gz`` contains ONLY world runtime assets, agent-visible
  ``scenarios/index.json`` + ``scenarios/<slug>/scenario.json`` (ZERO user-simulator script
  and ZERO held-out ground truth), and for τ²-bench ``scenarios/<slug>/world_init.json``
  (world initialization actions/data, NOT ground truth) so the world boots cleanly without
  ever unpacking the held-out suite archive.
- ``suite_release.tar.gz`` strictly holds ``user_simulator/index.json``,
  ``user_simulator/scenarios/<slug>.json``, ``verifier/index.json``,
  ``verifier/scenarios/<slug>.json``, ``release.json``, and ``proofs.json``.
"""

from __future__ import annotations

import copy
import gzip
import hashlib
import inspect
import io
import json
import logging
import re
import tarfile
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from ._errors import BenchError
from .runner_protocol import (
    WORLD_RUNTIME_CARD_ARITHMETIC,
    WORLD_RUNTIME_CONTAINER_SHELL,
    WORLD_RUNTIME_DISCRETE_EVENT_OPS,
    WORLD_RUNTIME_ENV_PACKAGE,
    WORLD_RUNTIME_FUNCTION_CALLING,
    WORLD_RUNTIME_HARBOR_BUNDLE,
    WORLD_RUNTIME_NOTEBOOK_CELLS,
    WORLD_RUNTIME_RETRO_SYNTHESIS,
    WORLD_RUNTIME_STATEFUL_GAME,
    WORLD_RUNTIME_SWE_REPO_PATCH,
    WORLD_RUNTIME_VERIFIABLE_REASONING,
)
from .upstream_tau import (
    DB_HASH_ALGO_TAU2,
    DB_HASH_ALGO_TAU_BENCH,
    MAX_ARCHIVE_MEMBERS,
    MAX_ARCHIVE_TOTAL_BYTES,
    LoadedTau2Domain,
    LoadedTauBenchDomain,
    UpstreamTaskSpec,
    _validate_archive_member_path,
    compute_tau_bench_expected_db_hash,
    derive_banking_read_log_allowlist,
    safe_extract_tar_gz,
)

logger = logging.getLogger(__name__)

WORLD_RUNTIME_TAU_BENCH = "tau_bench_world"
WORLD_RUNTIME_TAU2_BENCH = "tau2_bench_world"
BENCHMARK_WORLD_RUNTIMES = frozenset(
    {
        WORLD_RUNTIME_TAU_BENCH,
        WORLD_RUNTIME_TAU2_BENCH,
        WORLD_RUNTIME_FUNCTION_CALLING,
        WORLD_RUNTIME_VERIFIABLE_REASONING,
        WORLD_RUNTIME_CONTAINER_SHELL,
        WORLD_RUNTIME_SWE_REPO_PATCH,
        WORLD_RUNTIME_HARBOR_BUNDLE,
        WORLD_RUNTIME_RETRO_SYNTHESIS,
        WORLD_RUNTIME_DISCRETE_EVENT_OPS,
        WORLD_RUNTIME_STATEFUL_GAME,
        WORLD_RUNTIME_CARD_ARITHMETIC,
        WORLD_RUNTIME_NOTEBOOK_CELLS,
        WORLD_RUNTIME_ENV_PACKAGE,
    }
)
# Wave 1 & Phase 2 promoted world runtimes (kept for backwards-compatible introspection).
RESERVED_BENCHMARK_WORLD_RUNTIMES = frozenset(
    {
        WORLD_RUNTIME_HARBOR_BUNDLE,
        WORLD_RUNTIME_RETRO_SYNTHESIS,
        WORLD_RUNTIME_DISCRETE_EVENT_OPS,
        WORLD_RUNTIME_STATEFUL_GAME,
        WORLD_RUNTIME_CARD_ARITHMETIC,
        WORLD_RUNTIME_NOTEBOOK_CELLS,
    }
)

_SAFE_FILENAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,96}$")


def safe_task_slug(task_id: str) -> str:
    """Convert any upstream task ID into a deterministic, collision-free, filesystem-safe slug."""
    if _SAFE_FILENAME_RE.match(task_id) and task_id not in (".", ".."):
        return task_id
    prefix = re.sub(r"[^A-Za-z0-9._-]+", "_", task_id).strip("._-")[:48] or "task"
    digest = hashlib.sha256(task_id.encode("utf-8")).hexdigest()[:12]
    return f"{prefix}__{digest}"


_safe_task_slug = safe_task_slug


def _write_reproducible_tar_gz(
    archive_path: Path,
    files: Mapping[str, bytes],
) -> str:
    """Write a deterministic, reproducible ``.tar.gz`` archive and return its ``sha256:<hex>``."""
    archive_path.parent.mkdir(parents=True, exist_ok=True)
    buf = io.BytesIO()
    with (
        gzip.GzipFile(filename="", mode="wb", fileobj=buf, mtime=0) as gz,
        tarfile.open(fileobj=gz, mode="w", format=tarfile.PAX_FORMAT) as tf,
    ):
        for rel_path in sorted(files.keys()):
            raw = files[rel_path]
            info = tarfile.TarInfo(name=rel_path)
            info.size = len(raw)
            info.mtime = 0
            info.mode = 0o644
            info.uid = 0
            info.gid = 0
            info.uname = ""
            info.gname = ""
            tf.addfile(info, io.BytesIO(raw))
    archive_bytes = buf.getvalue()
    archive_path.write_bytes(archive_bytes)
    return "sha256:" + hashlib.sha256(archive_bytes).hexdigest()


def _attach_world_checksums(files: dict[str, bytes]) -> None:
    """Compute and attach ``world/manifest_checksums.json`` covering every ``world/*`` file."""
    checksums = {
        rel: "sha256:" + hashlib.sha256(raw).hexdigest()
        for rel, raw in sorted(files.items())
        if rel.startswith("world/") and rel != "world/manifest_checksums.json"
    }
    files["world/manifest_checksums.json"] = (
        json.dumps(checksums, indent=2, sort_keys=True) + "\n"
    ).encode("utf-8")


_EXECUTABLE_WORLD_SUFFIXES = frozenset({".py", ".pyc", ".pyo", ".so", ".dylib"})


def _verify_archive_digest(archive_path: Path, expected_digest: str) -> None:
    """Verify a sealed release archive file matches ``expected_digest`` BEFORE unpacking."""
    raw = expected_digest.strip().lower().removeprefix("sha256:")
    if not re.fullmatch(r"[0-9a-f]{64}", raw):
        raise BenchError(
            f"invalid expected_env_digest {expected_digest!r}; expected 'sha256:<64hex>'"
        )
    actual = hashlib.sha256(archive_path.read_bytes()).hexdigest()
    if actual != raw:
        raise BenchError(
            f"sealed environment archive digest mismatch for {archive_path}: "
            f"expected sha256:{raw}, got sha256:{actual}"
        )


def _verify_sealed_release_integrity(env_root: Path) -> None:
    """Verify ``release.json`` digest and per-file ``world/manifest_checksums.json`` BEFORE executing bundled code."""
    rel_path = env_root / "release.json"
    if rel_path.is_file():
        try:
            rel_data = json.loads(rel_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise BenchError(f"invalid release.json in sealed bundle: {exc}") from exc
        if (
            isinstance(rel_data, Mapping)
            and isinstance(rel_data.get("digest"), str)
            and rel_data["digest"].startswith("sha256:")
            and "splits" in rel_data
            and "task_selection" in rel_data
            and "parity_summary" in rel_data
        ):
            from .public_benchmarks import LockedBenchmarkRelease

            LockedBenchmarkRelease.from_dict(rel_data)

    world_dir = env_root / "world"
    has_executable_code = world_dir.is_dir() and (
        (world_dir / "tau2_bundle").is_dir()
        or any(
            (p.is_file() and p.suffix.lower() in _EXECUTABLE_WORLD_SUFFIXES)
            or p.name == "__pycache__"
            for p in world_dir.rglob("*")
        )
    )
    checksums_path = world_dir / "manifest_checksums.json"
    if has_executable_code and not checksums_path.is_file():
        raise BenchError(
            "sealed executable benchmark world contains executable code but is missing "
            "required world/manifest_checksums.json integrity manifest"
        )
    if checksums_path.is_file():
        try:
            checksums = json.loads(checksums_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise BenchError(f"corrupted world/manifest_checksums.json: {exc}") from exc
        if not isinstance(checksums, Mapping) or not checksums:
            raise BenchError(
                "world/manifest_checksums.json must be a non-empty mapping"
            )

        env_resolved = env_root.resolve()
        expected_rel_paths = set(checksums.keys())
        for rel_str, expected_digest in checksums.items():
            if not isinstance(rel_str, str) or not rel_str.startswith("world/"):
                raise BenchError(
                    f"invalid checksum path {rel_str!r} in world/manifest_checksums.json"
                )
            target = (env_root / rel_str).resolve()
            try:
                target.relative_to(env_resolved)
            except ValueError as exc:
                raise BenchError(
                    f"checksum path escapes bundle root: {rel_str!r}"
                ) from exc
            if not target.is_file():
                raise BenchError(f"sealed world file missing: {rel_str!r}")
            actual = "sha256:" + hashlib.sha256(target.read_bytes()).hexdigest()
            if actual != expected_digest:
                raise BenchError(
                    f"sealed world file checksum mismatch for {rel_str!r}: "
                    f"expected {expected_digest}, got {actual}"
                )

        # Fail closed if any unexpected code/bytecode/shared-lib file was injected into world/
        for candidate in world_dir.rglob("*"):
            rel_parts = candidate.relative_to(env_root).parts
            if "__pycache__" in rel_parts:
                raise BenchError(
                    f"forbidden __pycache__ directory found inside sealed world: "
                    f"{candidate.relative_to(env_root).as_posix()!r}"
                )
            if (
                candidate.is_file()
                and candidate.suffix.lower() in _EXECUTABLE_WORLD_SUFFIXES
            ):
                rel_code = candidate.relative_to(env_root).as_posix()
                if rel_code not in expected_rel_paths:
                    raise BenchError(
                        f"unlisted executable/code file found inside sealed world: {rel_code!r}"
                    )


def unpack_executable_benchmark_release(
    archive_path: str | Path,
    dest_dir: str | Path,
    *,
    max_members: int | None = None,
    max_total_bytes: int | None = None,
) -> Path:
    """Safely unpack a sealed executable benchmark release tarball."""
    kwargs: dict[str, Any] = {}
    if max_members is not None:
        kwargs["max_members"] = max_members
    if max_total_bytes is not None:
        kwargs["max_total_bytes"] = max_total_bytes
    return safe_extract_tar_gz(archive_path, dest_dir, **kwargs)


def _resolve_suite_arg(
    suite_archive: str | Path | None,
    suite_path: str | Path | None,
) -> str | Path | None:
    if suite_archive is not None and suite_path is not None:
        p1 = Path(suite_archive).expanduser().resolve()
        p2 = Path(suite_path).expanduser().resolve()
        if p1 != p2:
            raise BenchError(
                f"conflicting suite_archive ({p1}) and suite_path ({p2}) arguments"
            )
    return suite_archive if suite_archive is not None else suite_path


def _resolve_unpacked_release_dirs(
    env_archive: str | Path,
    *,
    suite_archive: str | Path | None = None,
    suite_path: str | Path | None = None,
    expected_env_digest: str | None = None,
    unpack_suite: bool = True,
    auto_discover_suite: bool = True,
    max_members: int | None = None,
    max_total_bytes: int | None = None,
) -> tuple[Path, Path | None, tempfile.TemporaryDirectory[str] | None]:
    """Unpack ``env_archive`` and optional ``suite_archive`` / ``suite_path``.

    Accepts:
    - Explicit tarball paths with arbitrary filenames (e.g. ``<digest>.tar.gz``).
    - Already-unpacked directories containing ``world/world_config.json``.
    - Sealed bundle directories containing ``environment_release.tar.gz`` (and
      optional sibling ``suite_release.tar.gz`` when no explicit suite is given
      and ``auto_discover_suite=True``).

    When ``unpack_suite=False``, ``suite_release.tar.gz`` is NEVER unpacked into
    temporary storage (preventing held-out verifier files from ever existing on
    disk while an untrusted agent executes).

    When ``expected_env_digest`` is provided, verifies the SHA-256 digest of the
    sealed environment tarball BEFORE extracting any files.
    """
    env_src = Path(env_archive).expanduser().resolve()
    if not env_src.exists():
        raise BenchError(f"sealed environment release path does not exist: {env_src}")

    effective_suite = _resolve_suite_arg(suite_archive, suite_path)
    suite_src: Path | None = None
    if effective_suite is not None and unpack_suite:
        suite_src = Path(effective_suite).expanduser().resolve()
        if not suite_src.exists():
            raise BenchError(f"sealed suite release path does not exist: {suite_src}")

    temp_dir: tempfile.TemporaryDirectory[str] | None = None

    def _ensure_temp() -> Path:
        nonlocal temp_dir
        if temp_dir is None:
            temp_dir = tempfile.TemporaryDirectory(prefix="alk_tau_release_")
        return Path(temp_dir.name)

    try:
        # 1. Resolve environment root
        if env_src.is_file():
            if expected_env_digest is not None:
                _verify_archive_digest(env_src, expected_env_digest)
            env_root = _ensure_temp() / "env"
            unpack_executable_benchmark_release(
                env_src,
                env_root,
                max_members=max_members,
                max_total_bytes=max_total_bytes,
            )
        elif (env_src / "environment_release.tar.gz").is_file():
            env_tar = env_src / "environment_release.tar.gz"
            if expected_env_digest is not None:
                _verify_archive_digest(env_tar, expected_env_digest)
            env_root = _ensure_temp() / "env"
            unpack_executable_benchmark_release(
                env_tar,
                env_root,
                max_members=max_members,
                max_total_bytes=max_total_bytes,
            )
            if (
                unpack_suite
                and auto_discover_suite
                and suite_src is None
                and (env_src / "suite_release.tar.gz").is_file()
            ):
                suite_src = env_src / "suite_release.tar.gz"
        elif (env_src / "world" / "world_config.json").is_file():
            if expected_env_digest is not None:
                raise BenchError(
                    "expected_env_digest requires a sealed environment tarball archive, "
                    f"not an unpacked directory: {env_src}"
                )
            env_root = env_src
        elif (
            not (env_src / "environment").is_symlink()
            and (env_src / "environment" / "world" / "world_config.json").is_file()
        ):
            if expected_env_digest is not None:
                raise BenchError(
                    "expected_env_digest requires a sealed environment tarball archive, "
                    f"not an unpacked directory: {env_src}"
                )
            env_root = env_src / "environment"
            if (
                unpack_suite
                and auto_discover_suite
                and suite_src is None
                and not (env_src / "suite").is_symlink()
                and (env_src / "suite").is_dir()
            ):
                suite_src = env_src / "suite"
        else:
            raise BenchError(
                f"environment release path {env_src} does not contain "
                "world/world_config.json or environment_release.tar.gz"
            )

        # 2. Resolve optional suite root (ONLY when unpack_suite=True)
        suite_root: Path | None = None
        if unpack_suite and suite_src is not None:
            if suite_src.is_file():
                suite_root = _ensure_temp() / "suite"
                unpack_executable_benchmark_release(
                    suite_src,
                    suite_root,
                    max_members=max_members,
                    max_total_bytes=max_total_bytes,
                )
            elif suite_src.is_dir():
                if (suite_src / "suite_release.tar.gz").is_file():
                    suite_root = _ensure_temp() / "suite"
                    unpack_executable_benchmark_release(
                        suite_src / "suite_release.tar.gz",
                        suite_root,
                        max_members=max_members,
                        max_total_bytes=max_total_bytes,
                    )
                else:
                    suite_root = suite_src

        return env_root, suite_root, temp_dir
    except Exception:
        if temp_dir is not None:
            temp_dir.cleanup()
        raise


def load_user_simulator_brief(
    suite_path: str | Path | None,
    task_id: str,
) -> dict[str, Any] | None:
    """Load ONLY the user-simulator brief for ``task_id`` without loading held-out verifier ground truth."""
    if suite_path is None:
        return None
    raw = Path(suite_path).expanduser().resolve()
    slug = safe_task_slug(task_id)
    candidate_rel_paths = (
        f"user_simulator/scenarios/{slug}.json",
        f"user_simulator/{slug}.json",
    )
    if raw.is_dir():
        for rel in candidate_rel_paths:
            p = raw / rel
            if p.is_file():
                payload = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(payload, Mapping):
                    return dict(payload)
        for folder in (raw / "user_simulator" / "scenarios", raw / "user_simulator"):
            if folder.is_dir():
                for jf in sorted(folder.glob("*.json")):
                    if jf.name == "index.json":
                        continue
                    payload = json.loads(jf.read_text(encoding="utf-8"))
                    if (
                        isinstance(payload, Mapping)
                        and str(payload.get("task_id") or "") == task_id
                    ):
                        return dict(payload)
        return None

    if raw.is_file() and tarfile.is_tarfile(raw):
        with tarfile.open(raw, mode="r:*") as tf:
            names = set(tf.getnames())
            for rel in candidate_rel_paths:
                if rel in names:
                    extracted = tf.extractfile(rel)
                    if extracted is not None:
                        payload = json.loads(extracted.read().decode("utf-8"))
                        if isinstance(payload, Mapping):
                            return dict(payload)
            for member in tf.getmembers():
                if not member.isfile():
                    continue
                if (
                    member.name.startswith("user_simulator/")
                    and member.name.endswith(".json")
                    and not member.name.endswith("/index.json")
                ):
                    extracted = tf.extractfile(member)
                    if extracted is not None:
                        payload = json.loads(extracted.read().decode("utf-8"))
                        if (
                            isinstance(payload, Mapping)
                            and str(payload.get("task_id") or "") == task_id
                        ):
                            return dict(payload)
    return None


def _read_safe_tar_json_member(
    tf: tarfile.TarFile,
    member: tarfile.TarInfo,
    *,
    virtual_root: Path,
    max_member_bytes: int = 16 * 1024 * 1024,
) -> dict[str, Any] | None:
    if member.issym() or member.islnk():
        raise BenchError(
            f"suite archive member {member.name!r} is a symlink or hardlink (rejected)"
        )
    if member.isdev() or member.ischr() or member.isblk() or member.isfifo():
        raise BenchError(
            f"suite archive member {member.name!r} is a device/fifo node (rejected)"
        )
    if not member.isreg():
        return None
    if member.size < 0 or member.size > min(max_member_bytes, MAX_ARCHIVE_TOTAL_BYTES):
        raise BenchError(
            f"suite archive member {member.name!r} has invalid size {member.size}"
        )
    _validate_archive_member_path(member.name, virtual_root)
    extracted = tf.extractfile(member)
    if extracted is None:
        return None
    with extracted:
        raw_bytes = extracted.read(max_member_bytes + 1)
    if len(raw_bytes) > max_member_bytes:
        raise BenchError(
            f"suite archive member {member.name!r} exceeded maximum allowed JSON size"
        )
    payload = json.loads(raw_bytes.decode("utf-8"))
    return dict(payload) if isinstance(payload, Mapping) else None


def load_verifier_ground_truth(
    suite_path: str | Path | None,
    task_id: str,
) -> dict[str, Any] | None:
    """Safely load held-out verifier ground truth for ``task_id`` from a suite archive or directory.

    Intended ONLY for the trusted controller AFTER an agent run finishes — never exposed
    to the agent or AgentWorldFacade. Validates paths, rejects symlinks/traversal, and
    caps member counts and sizes.
    """
    if suite_path is None:
        return None
    raw = Path(suite_path).expanduser().resolve()
    if not raw.exists():
        return None

    slug = safe_task_slug(task_id)
    candidate_rel_paths = (
        f"verifier/scenarios/{slug}.json",
        f"verifier/{slug}.json",
    )

    if raw.is_dir():
        for rel in candidate_rel_paths:
            candidate = raw / rel
            if candidate.is_symlink():
                raise BenchError(f"verifier file {rel!r} is a symlink (rejected)")
            resolved = candidate.resolve()
            try:
                resolved.relative_to(raw)
            except ValueError as exc:
                raise BenchError(
                    f"verifier path {rel!r} escapes suite directory"
                ) from exc
            if resolved.is_file():
                payload = json.loads(resolved.read_text(encoding="utf-8"))
                if isinstance(payload, Mapping):
                    return dict(payload)

        for folder in (raw / "verifier" / "scenarios", raw / "verifier"):
            if folder.is_dir() and not folder.is_symlink():
                for jf in sorted(folder.glob("*.json")):
                    if jf.name == "index.json" or jf.is_symlink():
                        continue
                    resolved = jf.resolve()
                    try:
                        resolved.relative_to(raw)
                    except ValueError as exc:
                        raise BenchError(
                            f"verifier file {jf} escapes suite directory"
                        ) from exc
                    if not resolved.is_file():
                        continue
                    payload = json.loads(resolved.read_text(encoding="utf-8"))
                    if (
                        isinstance(payload, Mapping)
                        and str(payload.get("task_id") or "") == task_id
                    ):
                        return dict(payload)

        sibling_tar = raw / "suite_release.tar.gz"
        if sibling_tar.is_file() and not sibling_tar.is_symlink():
            return load_verifier_ground_truth(sibling_tar, task_id)
        return None

    if raw.is_file() and tarfile.is_tarfile(raw):
        virtual_root = raw.parent / ".suite_virtual_root"
        try:
            with tarfile.open(raw, mode="r:*") as tf:
                members = tf.getmembers()
                if len(members) > MAX_ARCHIVE_MEMBERS:
                    raise BenchError(
                        f"suite archive member count ({len(members)}) exceeds limit ({MAX_ARCHIVE_MEMBERS})"
                    )
                by_name = {m.name: m for m in members}
                for rel in candidate_rel_paths:
                    member = by_name.get(rel)
                    if member is not None:
                        payload = _read_safe_tar_json_member(
                            tf, member, virtual_root=virtual_root
                        )
                        if payload is not None:
                            return payload

                for member in members:
                    if (
                        member.name.startswith("verifier/")
                        and member.name.endswith(".json")
                        and not member.name.endswith("/index.json")
                    ):
                        payload = _read_safe_tar_json_member(
                            tf, member, virtual_root=virtual_root
                        )
                        if (
                            payload is not None
                            and str(payload.get("task_id") or "") == task_id
                        ):
                            return payload
        except BenchError:
            raise
        except (
            tarfile.TarError,
            OSError,
            UnicodeDecodeError,
            json.JSONDecodeError,
        ) as exc:
            raise BenchError(
                f"failed to load verifier ground truth from suite archive {raw}: {exc}"
            ) from exc
    return None


def _load_scenarios_from_roots(
    env_root: Path,
    suite_root: Path | None,
    *,
    load_verifier: bool = True,
) -> tuple[
    dict[str, dict[str, Any]],
    dict[str, dict[str, Any] | None],
    dict[str, dict[str, Any]],
    dict[str, dict[str, Any]],
]:
    """Load agent-visible scenarios, world init states, and (when ``load_verifier=True``) user briefs & verifier tasks."""
    agent_tasks: dict[str, dict[str, Any]] = {}
    task_init_states: dict[str, dict[str, Any] | None] = {}
    user_briefs: dict[str, dict[str, Any]] = {}
    verifier_tasks: dict[str, dict[str, Any]] = {}

    roots = (env_root, suite_root) if load_verifier else (env_root,)
    for root in roots:
        if root is None:
            continue
        scenarios_dir = root / "scenarios"
        if scenarios_dir.is_dir():
            for sc_file in sorted(scenarios_dir.glob("*/scenario.json")):
                payload = json.loads(sc_file.read_text(encoding="utf-8"))
                agent_tasks[str(payload["task_id"])] = payload
            for init_file in sorted(scenarios_dir.glob("*/world_init.json")):
                payload = json.loads(init_file.read_text(encoding="utf-8"))
                tid = str(payload["task_id"])
                task_init_states[tid] = payload.get("initial_state")
                agent_tasks.setdefault(
                    tid, {"task_id": tid, "domain": payload.get("domain", "")}
                )

        # Backwards-compatible fallback for world/task_init/*.json
        legacy_init_dir = root / "world" / "task_init"
        if legacy_init_dir.is_dir():
            for init_file in sorted(legacy_init_dir.glob("*.json")):
                if init_file.name == "index.json":
                    continue
                payload = json.loads(init_file.read_text(encoding="utf-8"))
                tid = str(payload["task_id"])
                task_init_states.setdefault(tid, payload.get("initial_state"))
                agent_tasks.setdefault(
                    tid, {"task_id": tid, "domain": payload.get("domain", "")}
                )

        if not load_verifier:
            continue

        # User-simulator briefs (canonical: user_simulator/scenarios/<slug>.json)
        user_scenarios_dir = root / "user_simulator" / "scenarios"
        if user_scenarios_dir.is_dir():
            for uf_file in sorted(user_scenarios_dir.glob("*.json")):
                payload = json.loads(uf_file.read_text(encoding="utf-8"))
                user_briefs[str(payload["task_id"])] = payload
        user_dir = root / "user_simulator"
        if user_dir.is_dir():
            for uf_file in sorted(user_dir.glob("*.json")):
                if uf_file.name == "index.json":
                    continue
                payload = json.loads(uf_file.read_text(encoding="utf-8"))
                user_briefs.setdefault(str(payload["task_id"]), payload)

        # Held-out verifier ground truth (suite_release.tar.gz ONLY)
        verifier_dir = root / "verifier" / "scenarios"
        if verifier_dir.is_dir():
            for vf_file in sorted(verifier_dir.glob("*.json")):
                payload = json.loads(vf_file.read_text(encoding="utf-8"))
                verifier_tasks[str(payload["task_id"])] = payload

    return agent_tasks, task_init_states, user_briefs, verifier_tasks


def build_executable_world_files(
    domain_bundle: LoadedTauBenchDomain | LoadedTau2Domain,
    *,
    selected_tasks: Sequence[UpstreamTaskSpec] | None = None,
    upstream_revision: str | None = None,
) -> tuple[str, dict[str, bytes]]:
    """Build deterministic environment-release files (``world/*`` + agent-safe ``scenarios/*``).

    NEVER includes user-simulator scripts (``instruction``/``persona``/``ticket``) or
    held-out verifier ground truth (``gold_actions``, ``expected_*``, ``env_assertions``,
    ``nl_assertions``).

    When ``upstream_revision`` is provided, seals that requested pinned revision into
    ``world/world_config.json["upstream_revision"]`` while preserving the resolved
    checkout revision in ``source_upstream_revision``.
    """
    pinned_revision = (
        str(upstream_revision).strip()
        if upstream_revision and str(upstream_revision).strip()
        else domain_bundle.source.upstream_revision
    )
    files: dict[str, bytes] = {}
    if isinstance(domain_bundle, LoadedTauBenchDomain):
        world_runtime = WORLD_RUNTIME_TAU_BENCH
        files["world/wiki.md"] = domain_bundle.wiki.encode("utf-8")
        files["world/rules.json"] = (
            json.dumps(list(domain_bundle.rules), indent=2, ensure_ascii=False) + "\n"
        ).encode("utf-8")
        files["world/tools_schema.json"] = (
            json.dumps(
                [t.openai_schema for t in domain_bundle.tools],
                indent=2,
                sort_keys=True,
                ensure_ascii=False,
            )
            + "\n"
        ).encode("utf-8")
        # Seal raw upstream data/*.json bytes verbatim to preserve exact dict iteration order!
        for db_key, db_val in sorted(domain_bundle.initial_db.items()):
            raw_key = f"{db_key}.json"
            raw_bytes = domain_bundle.initial_db_raw_files.get(raw_key)
            if raw_bytes is not None:
                files[f"world/initial_db/{raw_key}"] = raw_bytes
            else:
                files[f"world/initial_db/{raw_key}"] = (
                    json.dumps(db_val, ensure_ascii=False) + "\n"
                ).encode("utf-8")
        for tool in domain_bundle.tools:
            if not tool.source_filename or tool.source_code is None:
                raise BenchError(
                    f"tool {tool.name!r} is missing source code required for executable sealing"
                )
            files[f"world/tools/{tool.source_filename}"] = tool.source_code.encode(
                "utf-8"
            )
        config = {
            "world_runtime": world_runtime,
            "benchmark_id": domain_bundle.benchmark_id,
            "domain": domain_bundle.domain,
            "upstream_revision": pinned_revision,
            "source_upstream_revision": domain_bundle.source.upstream_revision,
            "source_mode": domain_bundle.source.source_mode,
            "source_digest": domain_bundle.source.source_digest,
            "db_hash_algorithm": DB_HASH_ALGO_TAU_BENCH,
            "initial_db_hash": domain_bundle.initial_db_hash,
            "terminate_tools": list(domain_bundle.terminate_tools),
            "task_aliases": dict(domain_bundle.task_aliases),
            "default_max_turns": 30,
        }
        files["world/world_config.json"] = (
            json.dumps(config, indent=2, sort_keys=True) + "\n"
        ).encode("utf-8")
        _attach_world_checksums(files)

        if selected_tasks is not None:
            sc_index: dict[str, str] = {}
            for task in selected_tasks:
                slug = safe_task_slug(task.task_id)
                rel = f"scenarios/{slug}/scenario.json"
                sc_index[task.task_id] = rel
                files[rel] = (
                    json.dumps(
                        task.to_agent_visible_dict(),
                        indent=2,
                        sort_keys=True,
                        ensure_ascii=False,
                    )
                    + "\n"
                ).encode("utf-8")
            files["scenarios/index.json"] = (
                json.dumps(sc_index, indent=2, sort_keys=True) + "\n"
            ).encode("utf-8")

        return world_runtime, files

    if isinstance(domain_bundle, LoadedTau2Domain):
        world_runtime = WORLD_RUNTIME_TAU2_BENCH
        files["world/policy.md"] = domain_bundle.policy.encode("utf-8")
        files["world/rules.json"] = b"[]\n"
        # Expose assistant tools ONLY in agent-visible world/tools_schema.json
        files["world/tools_schema.json"] = (
            json.dumps(
                [t.openai_schema for t in domain_bundle.agent_tools],
                indent=2,
                sort_keys=True,
                ensure_ascii=False,
            )
            + "\n"
        ).encode("utf-8")
        files["world/user_tools_schema.json"] = (
            json.dumps(
                [
                    {
                        **copy.deepcopy(t.openai_schema),
                        "function": {
                            **copy.deepcopy(t.openai_schema.get("function") or {}),
                            "name": f"user:{t.name}",
                        },
                    }
                    for t in domain_bundle.user_tools
                ],
                indent=2,
                sort_keys=True,
                ensure_ascii=False,
            )
            + "\n"
        ).encode("utf-8")
        files["world/initial_db/agent_db.json"] = (
            json.dumps(domain_bundle.initial_agent_db, default=str) + "\n"
        ).encode("utf-8")
        if domain_bundle.initial_user_db is not None:
            files["world/initial_db/user_db.json"] = (
                json.dumps(domain_bundle.initial_user_db, default=str) + "\n"
            ).encode("utf-8")
        for rel_path, raw_bytes in sorted(domain_bundle.bundle_files.items()):
            files[f"world/tau2_bundle/{rel_path}"] = raw_bytes

        # Place agent-visible scenario metadata + non-secret world_init.json inside
        # scenarios/<slug>/ so Tau2BenchWorldRunner boots from environment_release.tar.gz ALONE!
        env_tasks = (
            list(selected_tasks)
            if selected_tasks is not None
            else [
                domain_bundle.tasks_by_id[tid]
                for tid in domain_bundle.base_task_ids
                if tid in domain_bundle.tasks_by_id
            ]
        )
        sc_index = {}
        for task in env_tasks:
            slug = safe_task_slug(task.task_id)
            sc_rel = f"scenarios/{slug}/scenario.json"
            init_rel = f"scenarios/{slug}/world_init.json"
            sc_index[task.task_id] = sc_rel
            files[sc_rel] = (
                json.dumps(
                    task.to_agent_visible_dict(),
                    indent=2,
                    sort_keys=True,
                    ensure_ascii=False,
                )
                + "\n"
            ).encode("utf-8")
            files[init_rel] = (
                json.dumps(
                    {
                        "task_id": task.task_id,
                        "slug": slug,
                        "domain": domain_bundle.domain,
                        "initial_state": task.initial_state,
                    },
                    indent=2,
                    sort_keys=True,
                    ensure_ascii=False,
                )
                + "\n"
            ).encode("utf-8")
        files["scenarios/index.json"] = (
            json.dumps(sc_index, indent=2, sort_keys=True) + "\n"
        ).encode("utf-8")

        config = {
            "world_runtime": world_runtime,
            "benchmark_id": domain_bundle.benchmark_id,
            "domain": domain_bundle.domain,
            "upstream_revision": pinned_revision,
            "source_upstream_revision": domain_bundle.source.upstream_revision,
            "source_mode": domain_bundle.source.source_mode,
            "source_digest": domain_bundle.source.source_digest,
            "db_hash_algorithm": DB_HASH_ALGO_TAU2,
            "initial_agent_db_hash": domain_bundle.initial_agent_db_hash,
            "initial_user_db_hash": domain_bundle.initial_user_db_hash,
            "task_aliases": dict(domain_bundle.task_aliases),
            "default_max_turns": 30,
        }
        files["world/world_config.json"] = (
            json.dumps(config, indent=2, sort_keys=True) + "\n"
        ).encode("utf-8")
        _attach_world_checksums(files)
        return world_runtime, files

    raise BenchError(f"unsupported domain_bundle type {type(domain_bundle).__name__!r}")


def _resolve_selected_domain_tasks(
    release: Any,
    domain_bundle: LoadedTauBenchDomain | LoadedTau2Domain,
) -> list[UpstreamTaskSpec]:
    """Strictly resolve every selected task ID against the loaded upstream domain (fail loud)."""
    selected_ids = list(release.task_selection.selected_task_ids)
    if not selected_ids:
        raise BenchError("release task_selection contains no selected_task_ids")

    aliases = dict(domain_bundle.task_aliases)
    resolved: list[UpstreamTaskSpec] = []
    unresolved: list[str] = []
    seen: set[str] = set()

    for raw_id in selected_ids:
        tid = raw_id if raw_id in domain_bundle.tasks_by_id else aliases.get(raw_id)
        if tid is None or tid not in domain_bundle.tasks_by_id:
            unresolved.append(str(raw_id))
            continue
        if tid not in seen:
            seen.add(tid)
            resolved.append(domain_bundle.tasks_by_id[tid])

    if unresolved:
        raise BenchError(
            f"selected task IDs could not be resolved against upstream domain "
            f"{domain_bundle.domain!r}: {unresolved[:10]}"
            + (f" (+{len(unresolved) - 10} more)" if len(unresolved) > 10 else "")
        )
    return resolved


def seal_executable_benchmark_bundle(
    release: Any,
    domain_bundle: LoadedTauBenchDomain | LoadedTau2Domain,
    output_dir: str | Path,
    *,
    parity_proof: Mapping[str, Any] | None = None,
    precompute_expected_hashes: bool = False,
) -> dict[str, Any]:
    """Seal reproducible ``environment_release.tar.gz``, ``suite_release.tar.gz``, ``release.json``, and ``proofs.json``.

    Strict two-archive isolation:
    - ``environment_release.tar.gz``: ``release.json``, ``world/*``, ``scenarios/index.json``,
      ``scenarios/<slug>/scenario.json`` (agent-safe fields ONLY), and for τ²-bench
      ``scenarios/<slug>/world_init.json`` (world setup, NOT ground truth).
    - ``suite_release.tar.gz``: ``release.json``, ``proofs.json``, ``user_simulator/index.json``,
      ``user_simulator/scenarios/<slug>.json``, ``verifier/index.json``, and
      ``verifier/scenarios/<slug>.json``.
    """
    from .tau_world_runner import _apply_tau2_initial_state, _replay_tau2_gold_actions

    out = Path(output_dir).expanduser().resolve()
    out.mkdir(parents=True, exist_ok=True)

    selected_tasks = _resolve_selected_domain_tasks(release, domain_bundle)
    release_manifest = (
        release.to_dict() if hasattr(release, "to_dict") else dict(release)
    )
    pinned_rev = str(release_manifest.get("upstream_revision") or "").strip() or None
    world_runtime, world_and_scenario_files = build_executable_world_files(
        domain_bundle,
        selected_tasks=selected_tasks,
        upstream_revision=pinned_rev,
    )
    release_manifest["world_runtime"] = world_runtime
    release_manifest["source_mode"] = domain_bundle.source.source_mode
    release_manifest["source_digest"] = domain_bundle.source.source_digest
    release_manifest["upstream_source_revision"] = (
        domain_bundle.source.upstream_revision
    )
    release_manifest["loaded_split_counts"] = dict(domain_bundle.split_counts)
    release_manifest["sealed_scenario_count"] = len(selected_tasks)
    release_manifest_bytes = (
        json.dumps(release_manifest, indent=2, sort_keys=True, ensure_ascii=False)
        + "\n"
    ).encode("utf-8")

    user_sim_files: dict[str, bytes] = {}
    user_sim_index: dict[str, str] = {}
    verifier_files: dict[str, bytes] = {}
    verifier_index: dict[str, str] = {}

    db_algo = (
        DB_HASH_ALGO_TAU_BENCH
        if isinstance(domain_bundle, LoadedTauBenchDomain)
        else DB_HASH_ALGO_TAU2
    )

    for task in selected_tasks:
        slug = safe_task_slug(task.task_id)

        us_rel = f"user_simulator/scenarios/{slug}.json"
        user_sim_index[task.task_id] = us_rel
        user_sim_files[us_rel] = (
            json.dumps(
                task.to_user_simulator_dict(),
                indent=2,
                sort_keys=True,
                ensure_ascii=False,
            )
            + "\n"
        ).encode("utf-8")

        exp_db_hash: str | None = None
        exp_user_db_hash: str | None = None
        if precompute_expected_hashes:
            if isinstance(domain_bundle, LoadedTauBenchDomain):
                exp_db_hash = compute_tau_bench_expected_db_hash(domain_bundle, task)
            else:
                if domain_bundle.domain == "banking_knowledge":
                    allowlist = derive_banking_read_log_allowlist(task.gold_actions)
                    sig = inspect.signature(domain_bundle.env_factory)
                    accepts_allowlist = "read_log_allowlist" in sig.parameters or any(
                        p.kind == inspect.Parameter.VAR_KEYWORD
                        for p in sig.parameters.values()
                    )
                    gold_env = (
                        domain_bundle.env_factory(read_log_allowlist=allowlist)
                        if accepts_allowlist
                        else domain_bundle.env_factory()
                    )
                else:
                    gold_env = domain_bundle.env_factory()
                _apply_tau2_initial_state(
                    gold_env,
                    task.initial_state,
                    tau2_models=domain_bundle.tau2_models,
                )
                _replay_tau2_gold_actions(
                    gold_env, task.gold_actions, task_id=task.task_id
                )
                exp_db_hash = str(gold_env.get_db_hash())
                uh = gold_env.get_user_db_hash()
                exp_user_db_hash = str(uh) if uh is not None else None

        vf_rel = f"verifier/scenarios/{slug}.json"
        verifier_index[task.task_id] = vf_rel
        verifier_files[vf_rel] = (
            json.dumps(
                task.to_verifier_dict(
                    expected_db_hash=exp_db_hash,
                    expected_user_db_hash=exp_user_db_hash,
                    db_hash_algorithm=db_algo,
                ),
                indent=2,
                sort_keys=True,
                ensure_ascii=False,
            )
            + "\n"
        ).encode("utf-8")

    user_sim_files["user_simulator/index.json"] = (
        json.dumps(user_sim_index, indent=2, sort_keys=True) + "\n"
    ).encode("utf-8")
    verifier_files["verifier/index.json"] = (
        json.dumps(verifier_index, indent=2, sort_keys=True) + "\n"
    ).encode("utf-8")

    env_archive_files: dict[str, bytes] = {
        "release.json": release_manifest_bytes,
        **world_and_scenario_files,
    }
    env_tar_path = out / "environment_release.tar.gz"
    env_tar_digest = _write_reproducible_tar_gz(env_tar_path, env_archive_files)

    proofs_payload = {
        "benchmark_id": release_manifest.get("benchmark_id"),
        "release_id": release_manifest.get("release_id"),
        "world_runtime": world_runtime,
        "source_mode": domain_bundle.source.source_mode,
        "source_digest": domain_bundle.source.source_digest,
        "environment_release_digest": env_tar_digest,
        "parity_proof": (
            copy.deepcopy(dict(parity_proof))
            if parity_proof is not None
            else release_manifest.get("parity_summary")
        ),
    }
    proofs_bytes = (
        json.dumps(proofs_payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    ).encode("utf-8")

    suite_archive_files: dict[str, bytes] = {
        "release.json": release_manifest_bytes,
        "proofs.json": proofs_bytes,
        **user_sim_files,
        **verifier_files,
    }
    suite_tar_path = out / "suite_release.tar.gz"
    suite_tar_digest = _write_reproducible_tar_gz(suite_tar_path, suite_archive_files)

    proofs_payload["suite_release_digest"] = suite_tar_digest
    proofs_bytes = (
        json.dumps(proofs_payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    ).encode("utf-8")

    release_json_path = out / "release.json"
    proofs_json_path = out / "proofs.json"
    release_json_path.write_bytes(release_manifest_bytes)
    proofs_json_path.write_bytes(proofs_bytes)

    return {
        "output_dir": str(out),
        "world_runtime": world_runtime,
        "environment_release": str(env_tar_path),
        "environment_release_digest": env_tar_digest,
        "suite_release": str(suite_tar_path),
        "suite_release_digest": suite_tar_digest,
        "release_manifest": str(release_json_path),
        "proofs_manifest": str(proofs_json_path),
        "scenario_count": len(selected_tasks),
    }


__all__ = [
    "BENCHMARK_WORLD_RUNTIMES",
    "WORLD_RUNTIME_CONTAINER_SHELL",
    "WORLD_RUNTIME_FUNCTION_CALLING",
    "WORLD_RUNTIME_SWE_REPO_PATCH",
    "WORLD_RUNTIME_TAU2_BENCH",
    "WORLD_RUNTIME_TAU_BENCH",
    "WORLD_RUNTIME_VERIFIABLE_REASONING",
    "build_executable_world_files",
    "load_user_simulator_brief",
    "load_verifier_ground_truth",
    "safe_task_slug",
    "seal_executable_benchmark_bundle",
    "unpack_executable_benchmark_release",
]
