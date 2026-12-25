"""Pure Harbor task-bundle parser and upstream task loader (zero execution).

Contains two surfaces:
1. ``_load_harbor_upstream_tasks`` — pure move of ``ContainerShellTaskRunner``'s
   existing upstream loader (zero behaviour change for existing shell benchmarks).
2. ``load_harbor_task_dir`` / ``load_harbor_suite`` — strict fail-closed Wave 1
   parser for ``HarborBundleTaskRunner`` (validates schema version, size limits,
   symlinks across the whole task dir, and withheld-dir isolation).
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

try:
    import tomllib  # Python 3.11+
except ImportError:  # pragma: no cover
    import tomli as tomllib  # type: ignore[import-not-found,no-redef]

from .._errors import BenchError
from ._task_images import parse_required_image

HARBOR_SCHEMA_VERSIONS: frozenset[str] = frozenset({"1.0", "1.1", "1.3", "1.4"})
WITHHELD_DIRS: frozenset[str] = frozenset({"solution", "tests", "verifier", "steps"})

MAX_TASK_TOML_BYTES = 256 * 1024
MAX_ENVIRONMENT_FILES = 5_000
MAX_ENVIRONMENT_BYTES = 64 * 1024 * 1024
MAX_INSTRUCTION_BYTES = 1 * 1024 * 1024

DEFAULT_AGENT_TIMEOUT_SECONDS = 300.0
DEFAULT_VERIFIER_TIMEOUT_SECONDS = 120.0

_FROM_RE = re.compile(
    r"^\s*FROM\s+(?:--platform=\S+\s+)?(\S+)", re.IGNORECASE | re.MULTILINE
)
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


class HarborTaskError(BenchError):
    """Fail-closed validation refusal while parsing a Harbor task directory."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


@dataclass(frozen=True)
class HarborTaskSpec:
    """Validated, agent-vs-verifier-separated specification of one Harbor task."""

    task_id: str
    qualified_name: str
    schema_version: str
    instruction: str
    starter_files: dict[str, str]
    starter_binary_files_b64: dict[str, str]
    setup_archive_sha256: str | None  # environment/setup.tar.gz
    required_image: str | None  # FROM line if environment/Dockerfile exists
    agent_timeout_seconds: float
    verifier_timeout_seconds: float
    verifier_user: str
    verifier_environment_mode: str
    reward_kinds: tuple[str, ...]
    metadata: dict[str, Any]
    # Held-out (never in env_files, never agent-visible)
    test_script: str | None
    test_outputs_py: str | None
    expected_flag_sha256: str | None
    withheld_solution_sha256: str | None  # digest only; patch itself is never sealed
    fail_to_pass: tuple[str, ...]
    pass_to_pass: tuple[str, ...]
    upstream_license_text: str | None = None
    upstream_notice_text: str | None = None
    required_image_source: str | None = None  # "task_toml" | "dockerfile_from" | None
    verifier_task_json: dict[str, Any] | None = None


def _validate_harbor_relative_path(rel_path: str) -> Path:
    if not isinstance(rel_path, str) or not rel_path.strip() or "\x00" in rel_path:
        raise HarborTaskError("harbor_path_unsafe", f"invalid relative path: {rel_path!r}")
    path = Path(rel_path)
    if path.is_absolute():
        raise HarborTaskError("harbor_path_unsafe", f"absolute path not allowed: {rel_path!r}")
    if ".." in path.parts:
        raise HarborTaskError("harbor_path_unsafe", f"parent traversal not allowed: {rel_path!r}")
    if any(part.lower() == ".git" for part in path.parts):
        raise HarborTaskError("harbor_path_unsafe", f".git path not allowed: {rel_path!r}")
    return path


def _read_confined_bytes(path: Path, root: Path, *, label: str) -> bytes:
    """Read a regular non-symlink file strictly inside ``root`` (refuses symlinks & escapes)."""
    # Check every ancestor between root and path for symlinks too.
    root_resolved = root.resolve()
    cur = path
    while cur != root and cur.parent != cur:
        if cur.is_symlink():
            raise HarborTaskError("harbor_symlink", f"symlink not allowed for {label}: {cur.name}")
        cur = cur.parent
    resolved = path.resolve()
    try:
        resolved.relative_to(root_resolved)
    except ValueError as exc:
        raise HarborTaskError(
            "harbor_path_unsafe", f"{label} escapes task directory: {path.name}"
        ) from exc
    if not resolved.is_file():
        raise HarborTaskError("harbor_path_unsafe", f"{label} is not a regular file: {path.name}")
    return resolved.read_bytes()


def _read_confined_utf8(path: Path, root: Path, *, label: str, code: str = "harbor_path_unsafe") -> str:
    raw = _read_confined_bytes(path, root, label=label)
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise HarborTaskError(code, f"{label} is not valid UTF-8: {exc}") from exc


def _parse_dockerfile_from(text: str) -> str | None:
    match = _FROM_RE.search(text)
    if match is None:
        return None
    image = match.group(1).strip()
    return image or None


def _hash_directory_digest(directory: Path, task_root: Path) -> str | None:
    if directory.is_symlink():
        raise HarborTaskError("harbor_symlink", f"withheld dir is a symlink: {directory.name}")
    if not directory.is_dir():
        return None
    root = directory.resolve()
    files = sorted(
        p for p in directory.rglob("*") if p.is_file() and not p.is_symlink()
    )
    if not files:
        return None
    digest = hashlib.sha256()
    for path in files:
        raw = _read_confined_bytes(path, task_root, label=f"solution/{path.name}")
        rel = path.resolve().relative_to(root).as_posix()
        digest.update(rel.encode("utf-8"))
        digest.update(b"\x00")
        digest.update(raw)
        digest.update(b"\x00")
    return digest.hexdigest()


def _load_json_string_list(path: Path, task_root: Path) -> tuple[str, ...]:
    if not path.exists() and not path.is_symlink():
        return ()
    text = _read_confined_utf8(path, task_root, label=path.name)
    try:
        parsed = json.loads(text)
    except ValueError as exc:
        raise HarborTaskError("harbor_schema_unsupported", f"invalid JSON in {path.name}: {exc}") from exc
    if not isinstance(parsed, list):
        raise HarborTaskError("harbor_schema_unsupported", f"{path.name} must be a JSON list")
    return tuple(str(item) for item in parsed if isinstance(item, str) and item.strip())


def _read_toml(path: Path, task_root: Path) -> dict[str, Any]:
    raw = _read_confined_bytes(path, task_root, label="task.toml")
    if len(raw) > MAX_TASK_TOML_BYTES:
        raise HarborTaskError(
            "harbor_too_large",
            f"task.toml exceeds {MAX_TASK_TOML_BYTES} bytes ({len(raw)} bytes)",
        )
    try:
        parsed = tomllib.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise HarborTaskError("harbor_schema_unsupported", f"invalid task.toml: {exc}") from exc
    if not isinstance(parsed, dict):
        raise HarborTaskError("harbor_schema_unsupported", "task.toml must decode to a table")
    return parsed


def _parse_positive_float(value: Any, default: float) -> float:
    if isinstance(value, bool):
        return default
    if isinstance(value, (int, float)) and value > 0:
        return float(value)
    return default


def load_harbor_task_dir(
    task_dir: Path,
    *,
    benchmark_id: str = "",
    domain: str = "",
) -> HarborTaskSpec:
    """Load and validate a single Harbor task directory (fail-closed, zero execution)."""
    tdir = Path(task_dir)
    if tdir.is_symlink():
        raise HarborTaskError("harbor_symlink", f"task dir is a symlink: {tdir.name}")
    if not tdir.is_dir():
        raise HarborTaskError("harbor_instruction_missing", f"task dir not found: {tdir}")

    task_id = tdir.name
    toml_path = tdir / "task.toml"
    toml_doc: dict[str, Any] = (
        _read_toml(toml_path, tdir) if (toml_path.exists() or toml_path.is_symlink()) else {}
    )

    raw_version = toml_doc.get("version", toml_doc.get("schema_version", "1.0"))
    schema_version = str(raw_version).strip() if raw_version is not None else "1.0"
    if schema_version not in HARBOR_SCHEMA_VERSIONS:
        raise HarborTaskError(
            "harbor_schema_unsupported",
            f"unsupported Harbor schema version {schema_version!r} in {tdir.name}",
        )

    inst_file = (
        tdir / "instruction.md"
        if ((tdir / "instruction.md").exists() or (tdir / "instruction.md").is_symlink())
        else tdir / "prompt.txt"
    )
    if not inst_file.exists() and not inst_file.is_symlink():
        raise HarborTaskError(
            "harbor_instruction_missing",
            f"neither instruction.md nor prompt.txt found in {tdir.name}",
        )
    inst_raw = _read_confined_bytes(inst_file, tdir, label=inst_file.name)
    if len(inst_raw) > MAX_INSTRUCTION_BYTES:
        raise HarborTaskError(
            "harbor_too_large",
            f"instruction exceeds {MAX_INSTRUCTION_BYTES} bytes ({len(inst_raw)} bytes)",
        )
    try:
        instruction = inst_raw.decode("utf-8").strip()
    except UnicodeDecodeError as exc:
        raise HarborTaskError(
            "harbor_instruction_missing",
            f"instruction file in {tdir.name} is not valid UTF-8: {exc}",
        ) from exc
    if not instruction:
        raise HarborTaskError(
            "harbor_instruction_missing",
            f"empty instruction file in {tdir.name}",
        )

    # Held-out verifier files (read before environment scan; never copied to starter_files)
    test_outputs_py: str | None = None
    for cand in (
        tdir / "tests" / "test_outputs.py",
        tdir / "verifier" / "tests" / "test_outputs.py",
    ):
        if cand.exists() or cand.is_symlink():
            test_outputs_py = _read_confined_utf8(cand, tdir, label=cand.name)
            break

    test_script: str | None = None
    test_sh = tdir / "tests" / "test.sh"
    if test_sh.exists() or test_sh.is_symlink():
        test_script = _read_confined_utf8(test_sh, tdir, label="tests/test.sh")

    verifier_task_json: dict[str, Any] | None = None
    for vt_cand, vt_label in (
        (tdir / "tests" / "task.json", "tests/task.json"),
        (tdir / "verifier" / "task.json", "verifier/task.json"),
    ):
        if vt_cand.exists() or vt_cand.is_symlink():
            raw_vt = _read_confined_utf8(vt_cand, tdir, label=vt_label)
            try:
                parsed_vt = json.loads(raw_vt)
            except ValueError as exc:
                raise HarborTaskError(
                    "harbor_schema_unsupported", f"invalid {vt_label}: {exc}"
                ) from exc
            if isinstance(parsed_vt, Mapping):
                verifier_task_json = dict(parsed_vt)
            break

    upstream_license_text: str | None = None
    ul_path = tdir / "tests" / "UPSTREAM_LICENSE"
    if ul_path.exists() or ul_path.is_symlink():
        ul_raw = _read_confined_utf8(ul_path, tdir, label="tests/UPSTREAM_LICENSE").strip()
        upstream_license_text = ul_raw or None

    upstream_notice_text: str | None = None
    for un_cand, un_label in (
        (tdir / "tests" / "UPSTREAM_NOTICE", "tests/UPSTREAM_NOTICE"),
        (tdir / "UPSTREAM_NOTICE", "UPSTREAM_NOTICE"),
    ):
        if un_cand.exists() or un_cand.is_symlink():
            un_raw = _read_confined_utf8(un_cand, tdir, label=un_label).strip()
            if un_raw:
                upstream_notice_text = un_raw
                break

    expected_flag_sha256: str | None = None
    flag_sha = tdir / "verifier" / "flag.sha256"
    flag_json = tdir / "verifier" / "flag.json"
    if flag_sha.exists() or flag_sha.is_symlink():
        expected_flag_sha256 = (
            _read_confined_utf8(flag_sha, tdir, label="verifier/flag.sha256").strip() or None
        )
    elif flag_json.exists() or flag_json.is_symlink():
        raw_fj = _read_confined_utf8(flag_json, tdir, label="verifier/flag.json")
        try:
            fj = json.loads(raw_fj)
        except ValueError as exc:
            raise HarborTaskError(
                "harbor_schema_unsupported", f"invalid verifier/flag.json: {exc}"
            ) from exc
        if isinstance(fj, Mapping):
            expected_flag_sha256 = str(fj.get("flag_sha256") or "").strip() or None

    if test_script is None and test_outputs_py is None and expected_flag_sha256 is None:
        raise HarborTaskError(
            "harbor_verifier_missing",
            f"no tests/test.sh, tests/test_outputs.py, or verifier/flag.* in {tdir.name}",
        )

    # Scan environment/ with strict symlink, withheld-root leak, path-safety, and size checks.
    starter_files: dict[str, str] = {}
    starter_bin: dict[str, str] = {}
    setup_archive_sha256: str | None = None
    required_image: str | None = None

    env_dir = tdir / "environment"
    if env_dir.is_symlink():
        raise HarborTaskError("harbor_symlink", f"environment/ is a symlink in {tdir.name}")

    if env_dir.is_dir():
        env_resolved = env_dir.resolve()
        withheld_roots = [
            (tdir / name).resolve()
            for name in WITHHELD_DIRS
            if (tdir / name).exists()
        ]
        file_count = 0
        total_bytes = 0
        for entry in sorted(env_dir.rglob("*")):
            if entry.is_symlink():
                raise HarborTaskError(
                    "harbor_symlink",
                    f"symlink not allowed under environment/: {entry.name}",
                )
            resolved_entry = entry.resolve()
            try:
                rel = resolved_entry.relative_to(env_resolved).as_posix()
            except ValueError as exc:
                raise HarborTaskError(
                    "harbor_path_unsafe",
                    f"environment entry escapes environment/: {entry}",
                ) from exc
            # Refuse any path resolving into the task's held-out dirs, or placing a top-level
            # withheld dir directly inside environment/ (while allowing normal app/tests/ repos).
            rel_parts = Path(rel).parts
            if rel_parts and rel_parts[0].lower() in WITHHELD_DIRS:
                raise HarborTaskError(
                    "harbor_withheld_leak",
                    f"withheld top-level path {rel!r} is reachable under environment/",
                )
            for wroot in withheld_roots:
                if resolved_entry == wroot or wroot in resolved_entry.parents:
                    raise HarborTaskError(
                        "harbor_withheld_leak",
                        f"environment/ entry resolves into withheld directory: {rel!r}",
                    )
            if not entry.is_file():
                continue
            _validate_harbor_relative_path(rel)
            file_count += 1
            if file_count > MAX_ENVIRONMENT_FILES:
                raise HarborTaskError(
                    "harbor_too_large",
                    f"environment/ exceeds {MAX_ENVIRONMENT_FILES} files",
                )
            raw_bytes = entry.read_bytes()
            total_bytes += len(raw_bytes)
            if total_bytes > MAX_ENVIRONMENT_BYTES:
                raise HarborTaskError(
                    "harbor_too_large",
                    f"environment/ exceeds {MAX_ENVIRONMENT_BYTES} bytes",
                )

            if rel == "setup.tar.gz":
                computed = hashlib.sha256(raw_bytes).hexdigest()
                sha_file = env_dir / "setup.sha256"
                if sha_file.exists() or sha_file.is_symlink():
                    sha_text = _read_confined_utf8(sha_file, tdir, label="environment/setup.sha256")
                    tokens = sha_text.strip().split()
                    declared = tokens[0].lower() if tokens else ""
                    if not _SHA256_RE.match(declared) or declared != computed:
                        raise HarborTaskError(
                            "harbor_path_unsafe",
                            f"setup.sha256 mismatch for setup.tar.gz in {tdir.name}",
                        )
                setup_archive_sha256 = computed
                starter_bin[rel] = base64.b64encode(raw_bytes).decode("ascii")
                continue

            if rel == "Dockerfile":
                required_image = _parse_dockerfile_from(raw_bytes.decode("utf-8", errors="replace"))

            try:
                starter_files[rel] = raw_bytes.decode("utf-8")
            except UnicodeDecodeError:
                starter_bin[rel] = base64.b64encode(raw_bytes).decode("ascii")

    # C7 / F-2: [environment].docker_image takes priority over environment/Dockerfile FROM
    # and strictly requires an immutable @sha256:<64hex> digest (moving tags are refused).
    # Legacy Dockerfile-only tasks keep allow_unpinned_dockerfile=True so setup.tar.gz-backed
    # tasks and unserved-detection fixtures keep parsing, while resolve_task_image() and
    # build_image_map_payload() still strictly reject any unpinned ref for image-backed execution.
    env_toml_section = (
        toml_doc.get("environment")
        if isinstance(toml_doc.get("environment"), Mapping)
        else {}
    )
    has_toml_docker_image = env_toml_section.get("docker_image") is not None
    try:
        parsed_image = parse_required_image(
            tdir, toml_doc, allow_unpinned_dockerfile=True
        )
    except BenchError as exc:
        msg = str(exc)
        if msg.startswith("harbor_image_not_pinned:"):
            raise HarborTaskError(
                "harbor_image_not_pinned",
                msg.split(":", 1)[1].strip(),
            ) from exc
        raise
    required_image_source: str | None = None
    if parsed_image is not None:
        required_image = parsed_image
        required_image_source = (
            "task_toml" if has_toml_docker_image else "dockerfile_from"
        )

    task_section = toml_doc.get("task") if isinstance(toml_doc.get("task"), Mapping) else {}
    agent_section = toml_doc.get("agent") if isinstance(toml_doc.get("agent"), Mapping) else {}
    verifier_section = (
        toml_doc.get("verifier") if isinstance(toml_doc.get("verifier"), Mapping) else {}
    )
    meta_section = (
        dict(toml_doc["metadata"]) if isinstance(toml_doc.get("metadata"), Mapping) else {}
    )
    if isinstance(task_section.get("description"), str) and task_section["description"].strip():
        meta_section.setdefault("description", task_section["description"].strip())
    meta_section.setdefault("source_format", "harbor_task_dir")
    meta_section.setdefault("harbor_schema_version", schema_version)
    if benchmark_id:
        meta_section.setdefault("benchmark_id", benchmark_id)
    if domain:
        meta_section.setdefault("domain", domain)

    raw_name = task_section.get("name")
    qualified_name = (
        str(raw_name).strip()
        if isinstance(raw_name, str) and raw_name.strip()
        else (f"{benchmark_id}/{task_id}" if benchmark_id else task_id)
    )

    reward_kinds: list[str] = []
    if test_script is not None:
        reward_kinds.append("harbor_reward_file")
    if test_outputs_py is not None:
        reward_kinds.append("pytest_test_outputs")
    if expected_flag_sha256 is not None:
        reward_kinds.append("ctf_flag_sha256")

    return HarborTaskSpec(
        task_id=task_id,
        qualified_name=qualified_name,
        schema_version=schema_version,
        instruction=instruction,
        starter_files=starter_files,
        starter_binary_files_b64=starter_bin,
        setup_archive_sha256=setup_archive_sha256,
        required_image=required_image,
        agent_timeout_seconds=_parse_positive_float(
            agent_section.get("timeout_sec"), DEFAULT_AGENT_TIMEOUT_SECONDS
        ),
        verifier_timeout_seconds=_parse_positive_float(
            verifier_section.get("timeout_sec"), DEFAULT_VERIFIER_TIMEOUT_SECONDS
        ),
        verifier_user=str(verifier_section.get("user") or "default").strip() or "default",
        verifier_environment_mode=(
            str(verifier_section.get("environment_mode") or "shared").strip() or "shared"
        ),
        reward_kinds=tuple(reward_kinds),
        metadata=meta_section,
        test_script=test_script,
        test_outputs_py=test_outputs_py,
        expected_flag_sha256=expected_flag_sha256,
        withheld_solution_sha256=_hash_directory_digest(tdir / "solution", tdir),
        fail_to_pass=_load_json_string_list(tdir / "tests" / "f2p.json", tdir),
        pass_to_pass=_load_json_string_list(tdir / "tests" / "p2p.json", tdir),
        upstream_license_text=upstream_license_text,
        upstream_notice_text=upstream_notice_text,
        required_image_source=required_image_source,
        verifier_task_json=verifier_task_json,
    )


def _discover_harbor_candidate_dirs(root: Path, *, require_valid_markers: bool = True) -> list[Path]:
    candidate_roots = [root / "tasks", root]
    task_dirs: list[Path] = []
    seen_dirs: set[Path] = set()
    for base in candidate_roots:
        if not base.is_dir():
            continue
        for child in sorted(base.iterdir()):
            if not child.is_dir() or child.name.startswith("."):
                continue
            if child.name == "tasks" and base == root:
                continue
            resolved = child.resolve()
            if resolved in seen_dirs:
                continue
            has_instruction = (child / "instruction.md").is_file() or (
                child / "prompt.txt"
            ).is_file()
            has_tests = (
                (child / "tests" / "test_outputs.py").is_file()
                or (child / "verifier" / "tests" / "test_outputs.py").is_file()
                or (child / "tests" / "test.sh").is_file()
                or (child / "verifier" / "flag.sha256").is_file()
                or (child / "verifier" / "flag.json").is_file()
            )
            has_any_marker = (
                has_instruction
                or has_tests
                or (child / "task.toml").exists()
                or (child / "task.toml").is_symlink()
                or (child / "environment").exists()
                or (child / "tests").exists()
                or (child / "verifier").exists()
            )
            if (has_instruction and has_tests) if require_valid_markers else has_any_marker:
                seen_dirs.add(resolved)
                task_dirs.append(child)
    return task_dirs


def _discover_harbor_task_dirs(root: Path) -> list[Path]:
    return _discover_harbor_candidate_dirs(root, require_valid_markers=True)


def load_harbor_suite_with_errors(
    root: Path,
    *,
    benchmark_id: str,
    domain: str,
) -> tuple[list[HarborTaskSpec], dict[str, str]]:
    """Load Harbor task directories under ``root``, collecting per-task refusals.

    Returns ``(valid_specs, errors_by_task_id)`` where ``errors_by_task_id`` maps
    each refused task directory name to ``"<code>: <message>"`` (fixing Opus P2-5b
    so one malformed task does not abort loading an entire suite).
    """
    task_dirs = _discover_harbor_candidate_dirs(Path(root), require_valid_markers=False)
    valid: list[HarborTaskSpec] = []
    errors: dict[str, str] = {}
    for tdir in task_dirs:
        try:
            valid.append(
                load_harbor_task_dir(tdir, benchmark_id=benchmark_id, domain=domain)
            )
        except HarborTaskError as exc:
            errors[tdir.name] = f"{exc.code}: {exc.message}"
    return valid, errors


def load_harbor_suite(
    root: Path,
    *,
    benchmark_id: str,
    domain: str,
    skip_invalid: bool = False,
) -> list[HarborTaskSpec]:
    """Load all Harbor task directories under ``root`` (or ``root/tasks``)."""
    if skip_invalid:
        valid, _ = load_harbor_suite_with_errors(
            root, benchmark_id=benchmark_id, domain=domain
        )
        return valid
    task_dirs = _discover_harbor_task_dirs(Path(root))
    return [
        load_harbor_task_dir(tdir, benchmark_id=benchmark_id, domain=domain)
        for tdir in task_dirs
    ]


def harbor_to_shell_definition(spec: HarborTaskSpec, cfg: Any) -> Any:
    """Convert a validated ``HarborTaskSpec`` into a ``_ShellTaskDefinition``.

    INV-2: Agent-visible ``metadata`` contains ONLY safe public source info
    (``{"source_format": "harbor_task_dir"}``); held-out verifier fields
    (``fail_to_pass``, ``pass_to_pass``, ``withheld_solution_sha256``, etc.)
    NEVER enter ``_ShellTaskDefinition.metadata`` or ``to_agent_visible_dict()``.
    """
    from .container_shell import _ShellTaskDefinition

    test_cmd = spec.test_script if spec.test_outputs_py is None else None
    return _ShellTaskDefinition(
        task_id=spec.task_id,
        benchmark_id=cfg.benchmark_id,
        split="test",
        domain=cfg.domain,
        prompt=spec.instruction,
        starter_files=dict(spec.starter_files),
        starter_binary_files_b64=dict(spec.starter_binary_files_b64),
        test_outputs_py=spec.test_outputs_py,
        test_command=test_cmd,
        expected_flag_sha256=spec.expected_flag_sha256,
        known_failure=(spec.task_id == cfg.known_failure_task_id),
        expected_verdict=("fail" if spec.task_id == cfg.known_failure_task_id else "pass"),
        metadata={"source_format": "harbor_task_dir"},
    )


def _load_harbor_upstream_tasks(root_dir: Path, cfg: Any) -> list[Any]:
    """Pure move of ``ContainerShellTaskRunner``'s upstream Harbor task loader (zero behaviour change)."""
    from .container_shell import _ShellTaskDefinition, _validate_relative_asset_path

    task_dirs = _discover_harbor_task_dirs(root_dir)
    loaded: list[Any] = []
    for tdir in task_dirs:
        task_id = tdir.name
        inst_file = (
            tdir / "instruction.md"
            if (tdir / "instruction.md").is_file()
            else tdir / "prompt.txt"
        )
        prompt = inst_file.read_text(encoding="utf-8").strip()

        starter_files: dict[str, str] = {}
        starter_bin: dict[str, str] = {}
        env_dir = tdir / "environment"
        if env_dir.is_dir():
            env_resolved = env_dir.resolve()
            for fpath in sorted(env_dir.rglob("*")):
                if not fpath.is_file() or fpath.is_symlink():
                    continue
                rel = fpath.resolve().relative_to(env_resolved).as_posix()
                _validate_relative_asset_path(rel)
                raw_bytes = fpath.read_bytes()
                try:
                    starter_files[rel] = raw_bytes.decode("utf-8")
                except UnicodeDecodeError:
                    starter_bin[rel] = base64.b64encode(raw_bytes).decode("ascii")

        test_outputs_py: str | None = None
        for cand in (
            tdir / "tests" / "test_outputs.py",
            tdir / "verifier" / "tests" / "test_outputs.py",
        ):
            if cand.is_file():
                test_outputs_py = cand.read_text(encoding="utf-8")
                break

        test_cmd: str | None = None
        if test_outputs_py is None and (tdir / "tests" / "test.sh").is_file():
            test_cmd = (tdir / "tests" / "test.sh").read_text(encoding="utf-8")

        expected_flag_sha: str | None = None
        if (tdir / "verifier" / "flag.sha256").is_file():
            expected_flag_sha = (
                (tdir / "verifier" / "flag.sha256").read_text(encoding="utf-8").strip()
            )
        elif (tdir / "verifier" / "flag.json").is_file():
            fj = json.loads(
                (tdir / "verifier" / "flag.json").read_text(encoding="utf-8")
            )
            if isinstance(fj, Mapping):
                expected_flag_sha = str(fj.get("flag_sha256") or "") or None

        loaded.append(
            _ShellTaskDefinition(
                task_id=task_id,
                benchmark_id=cfg.benchmark_id,
                split="test",
                domain=cfg.domain,
                prompt=prompt,
                starter_files=starter_files,
                starter_binary_files_b64=starter_bin,
                test_outputs_py=test_outputs_py,
                test_command=test_cmd,
                expected_flag_sha256=expected_flag_sha,
                known_failure=(task_id == cfg.known_failure_task_id),
                expected_verdict=(
                    "fail" if task_id == cfg.known_failure_task_id else "pass"
                ),
                metadata={"source_format": "harbor_task_dir"},
            )
        )
    return loaded


__all__ = [
    "DEFAULT_AGENT_TIMEOUT_SECONDS",
    "DEFAULT_VERIFIER_TIMEOUT_SECONDS",
    "HARBOR_SCHEMA_VERSIONS",
    "MAX_ENVIRONMENT_BYTES",
    "MAX_ENVIRONMENT_FILES",
    "MAX_INSTRUCTION_BYTES",
    "MAX_TASK_TOML_BYTES",
    "WITHHELD_DIRS",
    "HarborTaskError",
    "HarborTaskSpec",
    "_load_harbor_upstream_tasks",
    "harbor_to_shell_definition",
    "load_harbor_suite",
    "load_harbor_suite_with_errors",
    "load_harbor_task_dir",
]
