"""Portable, immutable environment bundles shared by local and hosted ALK.

The harness may discover an environment in a repository or generate missing pieces, but every
runtime receives the same sealed representation.  A bundle contains no resolved customer
secrets.  Runtime credentials are injected from ``SecretRef`` values when a job starts.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
from enum import Enum
from pathlib import Path, PurePosixPath
from typing import Any

from pydantic import BaseModel, Field, JsonValue, model_validator

from .public_material import is_public_pem, inspect_public_file, is_public_npm_config

BUNDLE_SCHEMA_VERSION = "futureagi.environment-bundle.v1"
BUNDLE_MANIFEST = "manifest.json"


class BundleError(RuntimeError):
    """A bundle is unsafe, incomplete, or no longer matches its digest."""


class RuntimeKind(str, Enum):
    COMPOSE = "compose"
    PROCESS = "process"
    EXTERNAL = "external"


class CapabilityProtocol(str, Enum):
    HTTP = "http"
    MCP = "mcp"
    POSTGRES = "postgres"
    SQLITE = "sqlite"
    LIVEKIT = "livekit"
    TCP = "tcp"
    CLICKHOUSE = "clickhouse"
    REDIS = "redis"
    MONGODB = "mongodb"
    MYSQL = "mysql"
    AMQP = "amqp"
    KAFKA = "kafka"
    NATS = "nats"
    S3 = "s3"
    GRPC = "grpc"
    BOLT = "bolt"


class BundleRuntime(BaseModel):
    kind: RuntimeKind
    document: str | None = None
    control_service: str | None = None
    command: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _has_entrypoint(self) -> "BundleRuntime":
        if self.kind is RuntimeKind.COMPOSE and not self.document:
            raise ValueError("compose runtime requires a document")
        if self.kind is RuntimeKind.PROCESS and not self.command:
            raise ValueError("process runtime requires a command")
        if self.document:
            _safe_relative(self.document)
        return self


class Capability(BaseModel):
    protocol: CapabilityProtocol
    service: str | None = None
    container_port: int | None = Field(default=None, ge=1, le=65535)
    path: str | None = None
    configuration_name: str | None = None
    metadata: dict[str, JsonValue] = Field(default_factory=dict)


class ReadinessProbe(BaseModel):
    capability: str
    path: str | None = None
    timeout_seconds: float = Field(default=120.0, gt=0, le=1800)
    interval_seconds: float = Field(default=1.0, gt=0, le=60)


class BundleProvenance(BaseModel):
    source_kind: str
    repository: str | None = None
    commit: str | None = None
    source_digest: str
    generator: str = "fi.alk.harness"
    generator_version: str = "1"
    adopted_files: list[str] = Field(default_factory=list)
    generated_files: list[str] = Field(default_factory=list)
    import_walk_fallback: bool = False
    unparsed_python_files: list[str] = Field(default_factory=list)


class BundleFile(BaseModel):
    path: str
    sha256: str
    size: int = Field(ge=0)

    @model_validator(mode="after")
    def _valid_path(self) -> "BundleFile":
        _safe_relative(self.path)
        return self


class EnvironmentBundle(BaseModel):
    schema_version: str = BUNDLE_SCHEMA_VERSION
    name: str
    digest: str
    runtime: BundleRuntime
    services: list[str] = Field(default_factory=list)
    capabilities: dict[str, Capability] = Field(default_factory=dict)
    readiness: list[ReadinessProbe] = Field(default_factory=list)
    provenance: BundleProvenance
    files: list[BundleFile] = Field(default_factory=list)
    metadata: dict[str, JsonValue] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _validate_manifest(self) -> "EnvironmentBundle":
        if self.schema_version != BUNDLE_SCHEMA_VERSION:
            raise ValueError(f"bundle_schema_unsupported: {self.schema_version}")
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", self.digest):
            raise ValueError("bundle_digest_invalid")
        missing = [
            p.capability
            for p in self.readiness
            if p.capability not in self.capabilities
        ]
        if missing:
            raise ValueError(
                "readiness_capability_missing: " + ", ".join(sorted(set(missing)))
            )
        _reject_secret_values(self.model_dump(exclude={"digest"}))
        return self


_SECRET_FIELD = re.compile(
    r"(^|_)(api_?key|api_?secret|authorization|credential|password|private_?key|secret|token)(_|$)",
    re.IGNORECASE,
)
_SECRET_FILES = {".env", ".env.local", ".npmrc", ".pypirc", "credentials", "id_rsa"}


def _safe_relative(value: str) -> PurePosixPath:
    path = PurePosixPath(value)
    if path.is_absolute() or not value or ".." in path.parts:
        raise ValueError(f"bundle_path_unsafe: {value}")
    return path


def _reject_secret_values(value: Any, path: tuple[str, ...] = ()) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            current = (*path, str(key))
            # References and configuration variable names are identifiers, never values.
            # Symbolic harness placeholders for derived world DB passwords are also never resolved secrets.
            if str(key) in {"secret_refs", "configuration_name"}:
                continue
            if (
                _SECRET_FIELD.search(str(key))
                and item not in (None, "", {}, [], "{{WORLD_DATABASE_PASSWORD}}")
            ):
                raise ValueError("resolved_secret_forbidden: " + ".".join(current))
            _reject_secret_values(item, current)
    elif isinstance(value, list):
        for index, item in enumerate(value):
            _reject_secret_values(item, (*path, str(index)))


def _iter_files(root: Path) -> list[Path]:
    files: list[Path] = []
    for path in sorted(root.rglob("*")):
        if path.name == BUNDLE_MANIFEST or path.is_dir():
            continue
        if path.is_symlink():
            raise BundleError(f"bundle_symlink_forbidden: {path.relative_to(root)}")
        if not path.is_file():
            raise BundleError(f"bundle_entry_unsupported: {path.relative_to(root)}")
        files.append(path)
    return files


def _inspect_file(root: Path, path: Path, *, admissions=(), fixture=None) -> BundleFile:
    relative = path.relative_to(root).as_posix()
    _safe_relative(relative)
    if (path.name in _SECRET_FILES and not is_public_npm_config(path)) or (
        path.suffix.lower() in {".pem", ".key", ".p12", ".pfx"}
        and not is_public_pem(path)
        and not (path.suffix.lower() == ".key" and fixture is not None)
    ):
        raise BundleError(f"bundle_secret_file_forbidden: {relative}")
    try:
        digest, size = inspect_public_file(path, admissions, fixture=fixture)
    except ValueError as exc:
        raise BundleError(f"bundle_secret_material_detected: {relative}: {exc}") from exc
    return BundleFile(path=relative, sha256=digest, size=size)


def _bundle_digest(manifest: dict[str, Any], files: list[BundleFile]) -> str:
    core = dict(manifest)
    core.pop("digest", None)
    core.pop("files", None)
    digest = hashlib.sha256(
        json.dumps(
            core, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode()
    )
    for record in files:
        encoded = record.model_dump_json().encode()
        digest.update(len(encoded).to_bytes(8, "big"))
        digest.update(encoded)
    return "sha256:" + digest.hexdigest()


def seal_bundle(
    root: str | Path, manifest: EnvironmentBundle | dict[str, Any]
) -> EnvironmentBundle:
    """Validate and seal a prepared bundle directory with a content digest.

    The operation is idempotent: sealing unchanged contents produces the same manifest and
    digest.  ``manifest.json`` is replaced atomically only after all validation succeeds.
    """
    root = Path(root).expanduser().resolve()
    if not root.is_dir():
        raise BundleError(f"bundle_root_missing: {root}")
    raw = (
        manifest.model_dump(mode="json")
        if isinstance(manifest, EnvironmentBundle)
        else dict(manifest)
    )
    raw.setdefault("schema_version", BUNDLE_SCHEMA_VERSION)
    raw["digest"] = "sha256:" + "0" * 64
    raw["files"] = []
    files = [_inspect_file(root, path) for path in _iter_files(root)]
    raw["files"] = [record.model_dump(mode="json") for record in files]
    # Hash the fully normalized representation. Optional/default fields must participate in the
    # same way both before and after a JSON round trip or verification will disagree with seal.
    normalized = EnvironmentBundle.model_validate(raw).model_dump(mode="json")
    normalized["digest"] = _bundle_digest(normalized, files)
    sealed = EnvironmentBundle.model_validate(normalized)
    target = root / BUNDLE_MANIFEST
    temporary = root / f".{BUNDLE_MANIFEST}.tmp-{os.getpid()}"
    temporary.write_text(sealed.model_dump_json(indent=2) + "\n", encoding="utf-8")
    temporary.replace(target)
    return sealed


def load_bundle(root: str | Path, *, verify: bool = True) -> EnvironmentBundle:
    root = Path(root).expanduser().resolve()
    target = root / BUNDLE_MANIFEST
    if not target.is_file():
        raise BundleError(f"bundle_manifest_missing: {target}")
    try:
        bundle = EnvironmentBundle.model_validate_json(
            target.read_text(encoding="utf-8")
        )
    except (OSError, ValueError) as exc:
        raise BundleError(f"bundle_manifest_invalid: {exc}") from exc
    if verify:
        actual = [_inspect_file(root, path) for path in _iter_files(root)]
        expected = [item.model_dump() for item in bundle.files]
        if [item.model_dump() for item in actual] != expected:
            raise BundleError("bundle_files_changed")
        digest = _bundle_digest(bundle.model_dump(mode="json"), actual)
        if digest != bundle.digest:
            raise BundleError("bundle_digest_mismatch")
    return bundle


_COPY_IGNORED = {
    ".git",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".venv",
    "__pycache__",
    "node_modules",
}


def _copy_generated_runtime_context(
    session: Path, staging: Path, generated: list[str]
) -> Path | None:
    source = session / "generated-runtime-context"
    if not source.is_dir():
        return None
    target = staging / "services" / "generated-runtime"
    shutil.copytree(source, target)
    for path in sorted(target.rglob("*")):
        if path.is_file():
            generated.append(path.relative_to(staging).as_posix())
    plan = session / "generated-runtime.json"
    if plan.is_file():
        try:
            portable_plan = json.loads(plan.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise BundleError(f"bundle_generated_runtime_plan_invalid: {exc}") from exc
        portable_plan["context_directory"] = "services/generated-runtime"
        (staging / plan.name).write_text(
            json.dumps(portable_plan, indent=2), encoding="utf-8"
        )
        generated.append(plan.name)
    return target


def _portable_managed_compose(
    compose: Path,
    *,
    source: Path,
    session: Path,
    generated_context: Path | None,
) -> dict[str, Any]:
    """Rewrite harness-generated host paths to paths inside the sealed bundle."""
    try:
        document = json.loads(compose.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise BundleError(f"bundle_managed_compose_invalid: {exc}") from exc
    generated_source = session / "generated-runtime-context"

    def portable_path(raw: str) -> str:
        value = Path(raw)
        resolved = (
            value.resolve()
            if value.is_absolute()
            else (compose.parent / value).resolve()
        )
        try:
            relative = resolved.relative_to(source)
        except ValueError:
            relative = None
        if relative is not None:
            return (Path("services/source") / relative).as_posix()
        if generated_context is not None and resolved == generated_source.resolve():
            return "services/generated-runtime"
        raise BundleError(f"bundle_build_or_mount_path_outside_submission: {raw}")

    services = document.get("services", {}) if isinstance(document, dict) else {}
    for service in services.values() if isinstance(services, dict) else []:
        if not isinstance(service, dict):
            continue
        build = service.get("build")
        if isinstance(build, str):
            service["build"] = portable_path(build)
        elif isinstance(build, dict) and build.get("context"):
            build["context"] = portable_path(str(build["context"]))
        volumes = service.get("volumes", [])
        rewritten: list[Any] = []
        for volume in volumes if isinstance(volumes, list) else []:
            if isinstance(volume, str):
                parts = volume.split(":", 2)
                if parts and Path(parts[0]).is_absolute():
                    parts[0] = portable_path(parts[0])
                rewritten.append(":".join(parts))
            elif isinstance(volume, dict) and volume.get("type") == "bind":
                item = dict(volume)
                item["source"] = portable_path(str(item.get("source", "")))
                rewritten.append(item)
            else:
                rewritten.append(volume)
        if isinstance(volumes, list):
            service["volumes"] = rewritten
    return document


def _resolve_bundle_subfolder(
    source: Path,
    session: Path,
    subfolder: str | Path | None,
) -> tuple[Path | None, str]:
    from .source_folder import SubfolderNotFound, agent_folder

    raw: str | Path | None = subfolder
    if raw is None:
        job_path = session / "job.json"
        if job_path.is_file():
            try:
                saved_job = json.loads(job_path.read_text(encoding="utf-8"))
                saved_source = saved_job.get("source") or {}
                raw = saved_source.get("subfolder")
            except (OSError, json.JSONDecodeError, AttributeError):
                raw = None
    if raw is None:
        return None, ""
    text = str(raw).strip()
    if not text or text == ".":
        return None, ""
    resolved_source = source.resolve()
    try:
        folder = agent_folder(resolved_source, text)
    except SubfolderNotFound as exc:
        raise BundleError(f"bundle_subfolder_invalid: {text}") from exc
    return folder, text


def _compose_referenced_paths(
    compose: Path,
    *,
    source: Path,
    session: Path,
    project_dir: Path | None = None,
    service_filter: str | None = None,
    widen_to_source: list[bool] | None = None,
    _visited: set[tuple[Path, str | None]] | None = None,
) -> list[Path]:
    import yaml

    from .compose_security import _build_paths, _env_file_paths, _host_path
    from .provision import _TagLoader

    compose_resolved = compose.resolve()
    visited = _visited if _visited is not None else set()
    visit_key = (compose_resolved, service_filter)
    if visit_key in visited:
        return []
    visited.add(visit_key)

    try:
        documents = list(
            yaml.load_all(
                compose_resolved.read_text(encoding="utf-8"), Loader=_TagLoader
            )
        )
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise BundleError(
            f"bundle_compose_unreadable: {compose_resolved.name}"
        ) from exc

    file_dir = compose_resolved.parent
    base_dir = project_dir.resolve() if project_dir is not None else file_dir
    refs: list[Path] = []

    def _add_path(
        raw_value: str, *, anchor: Path, allow_var_widen: bool = True
    ) -> Path | None:
        val = raw_value.strip()
        if not val:
            return None
        if val.startswith("~"):
            raise BundleError(f"bundle_compose_path_outside_source: {val}")
        if "$" in val:
            if allow_var_widen:
                if widen_to_source is not None:
                    widen_to_source[0] = True
                return None
            raise BundleError(f"bundle_compose_path_outside_source: {val}")
        cand = Path(val)
        resolved = cand.resolve() if cand.is_absolute() else (anchor / cand).resolve()
        if resolved.is_relative_to(session):
            return None
        if not resolved.is_relative_to(source):
            raise BundleError(f"bundle_compose_path_outside_source: {val}")
        if resolved.exists():
            refs.append(resolved)
            return resolved
        return None

    for document in documents:
        if document is None:
            continue
        if not isinstance(document, dict):
            raise BundleError(f"bundle_compose_unreadable: {compose_resolved.name}")

        if service_filter is None:
            # Top-level include entries (Compose Specification), recursed with cycle guard.
            includes = document.get("include")
            if isinstance(includes, list):
                for entry in includes:
                    if isinstance(entry, str):
                        target = _add_path(entry, anchor=file_dir)
                        if target is not None and target.is_file():
                            refs.extend(
                                _compose_referenced_paths(
                                    target,
                                    source=source,
                                    session=session,
                                    widen_to_source=widen_to_source,
                                    _visited=visited,
                                )
                            )
                    elif isinstance(entry, dict):
                        proj_dir = entry.get("project_directory")
                        resolved_proj: Path | None = None
                        if isinstance(proj_dir, str):
                            resolved_proj = _add_path(proj_dir, anchor=file_dir)
                        inc_targets: list[Path] = []
                        inc_paths = entry.get("path")
                        if isinstance(inc_paths, str):
                            target = _add_path(inc_paths, anchor=file_dir)
                            if target is not None and target.is_file():
                                inc_targets.append(target)
                        elif isinstance(inc_paths, list):
                            for item in inc_paths:
                                if isinstance(item, str):
                                    target = _add_path(item, anchor=file_dir)
                                    if target is not None and target.is_file():
                                        inc_targets.append(target)
                        env_anchor = resolved_proj or base_dir
                        for env_path in _env_file_paths(entry.get("env_file")):
                            _add_path(
                                env_path, anchor=env_anchor, allow_var_widen=False
                            )
                        for target in inc_targets:
                            refs.extend(
                                _compose_referenced_paths(
                                    target,
                                    source=source,
                                    session=session,
                                    project_dir=resolved_proj,
                                    widen_to_source=widen_to_source,
                                    _visited=visited,
                                )
                            )

            # Top-level secrets and configs file references.
            for key in ("secrets", "configs"):
                specs = document.get(key)
                if isinstance(specs, dict):
                    for spec in specs.values():
                        if isinstance(spec, dict) and spec.get("file"):
                            _add_path(str(spec["file"]), anchor=base_dir)

        services = document.get("services")
        if not isinstance(services, dict):
            continue

        selected_services = (
            [services[service_filter]]
            if service_filter is not None and service_filter in services
            else ([] if service_filter is not None else list(services.values()))
        )

        for service in selected_services:
            if not isinstance(service, dict):
                continue
            for build_path in _build_paths(service.get("build")):
                _add_path(build_path, anchor=base_dir)
            for env_path in _env_file_paths(service.get("env_file")):
                _add_path(env_path, anchor=base_dir, allow_var_widen=False)
            for label_path in _env_file_paths(service.get("label_file")):
                _add_path(label_path, anchor=base_dir)
            extends = service.get("extends")
            if isinstance(extends, str):
                ext_service = extends.strip() or None
                if ext_service is not None:
                    refs.extend(
                        _compose_referenced_paths(
                            compose_resolved,
                            source=source,
                            session=session,
                            project_dir=project_dir,
                            service_filter=ext_service,
                            widen_to_source=widen_to_source,
                            _visited=visited,
                        )
                    )
            elif isinstance(extends, dict):
                ext_service = str(extends.get("service") or "").strip() or None
                if extends.get("file"):
                    ext_target = _add_path(str(extends["file"]), anchor=file_dir)
                    if ext_target is not None and ext_target.is_file():
                        refs.extend(
                            _compose_referenced_paths(
                                ext_target,
                                source=source,
                                session=session,
                                service_filter=ext_service,
                                widen_to_source=widen_to_source,
                                _visited=visited,
                            )
                        )
                elif ext_service is not None:
                    refs.extend(
                        _compose_referenced_paths(
                            compose_resolved,
                            source=source,
                            session=session,
                            project_dir=project_dir,
                            service_filter=ext_service,
                            widen_to_source=widen_to_source,
                            _visited=visited,
                        )
                    )
            volumes = service.get("volumes")
            if isinstance(volumes, list):
                for vol in volumes:
                    if isinstance(vol, str):
                        short_host, sep, _ = vol.partition(":")
                        if sep and "$" in short_host:
                            if widen_to_source is not None:
                                widen_to_source[0] = True
                            continue
                    elif (
                        isinstance(vol, dict)
                        and str(vol.get("type") or "bind") == "bind"
                    ):
                        raw_src = str(vol.get("source") or "").strip()
                        if "$" in raw_src:
                            if widen_to_source is not None:
                                widen_to_source[0] = True
                            continue
                    host_src = _host_path(vol)
                    if host_src is None or host_src == "/dev/null":
                        continue
                    _add_path(host_src, anchor=base_dir)
    return refs


def _unparsed_python_files(source: Path, folder: Path) -> list[str]:
    import ast

    unparsed: list[str] = []
    if not folder.is_dir():
        return unparsed
    for path in sorted(folder.rglob("*.py")):
        if not path.is_file() or path.is_symlink():
            continue
        try:
            rel = path.relative_to(source)
        except ValueError:
            continue
        if any(part in _COPY_IGNORED for part in rel.parts):
            continue
        try:
            ast.parse(path.read_text(encoding="utf-8", errors="replace"), filename=str(rel))
        except (SyntaxError, ValueError, OSError):
            unparsed.append(rel.as_posix())
    return unparsed


def _bundle_source_roots(
    source: Path,
    session: Path,
    subfolder_path: Path | None,
    subfolder_text: str,
    compose: Path | None,
) -> tuple[list[Path], bool, list[str]]:
    if subfolder_path is None:
        return [source], False, []
    from .credentials import imported_by_agent

    roots: list[Path] = [subfolder_path]
    # Include files directly in each parent folder between source and subfolder_path.
    for parent in subfolder_path.parents:
        if not parent.is_relative_to(source):
            break
        try:
            for entry in sorted(parent.iterdir()):
                if entry.is_file() or entry.is_symlink():
                    roots.append(entry)
        except OSError:
            pass
        if parent == source:
            break
    # Include source files imported by the agent from elsewhere in the repository.
    import_walk_fallback = False
    unparsed_py: list[str] = []
    if subfolder_text:
        import_stopped = [False]
        import_limit_cut = [False]
        for reached in imported_by_agent(
            source,
            subfolder_text,
            stopped=import_stopped,
            limit_cut=import_limit_cut,
        ):
            resolved = reached.resolve()
            if resolved.is_relative_to(source) and resolved.exists():
                roots.append(resolved)
        if import_limit_cut[0]:
            import_walk_fallback = True
        if import_stopped[0] or import_limit_cut[0]:
            unparsed_py = _unparsed_python_files(source, subfolder_path)
    # Include the selected compose file and its referenced build contexts/Dockerfiles/bind mounts.
    compose_widen = [False]
    if compose is not None:
        resolved_compose = compose.resolve()
        if resolved_compose.is_relative_to(source) and resolved_compose.exists():
            roots.append(resolved_compose)
        if resolved_compose.is_file():
            roots.extend(
                _compose_referenced_paths(
                    resolved_compose,
                    source=source,
                    session=session,
                    widen_to_source=compose_widen,
                )
            )
    if import_walk_fallback or compose_widen[0]:
        return [source], import_walk_fallback, unparsed_py
    return roots, import_walk_fallback, unparsed_py


def _iter_source_paths(source: Path, roots: list[Path]) -> list[Path]:
    seen: set[Path] = set()
    collected: list[Path] = []
    for root in roots:
        if root == source:
            candidates = list(source.rglob("*"))
        elif root.is_symlink() or root.is_file():
            candidates = [root]
        else:
            candidates = [root, *root.rglob("*")]
        for path in candidates:
            if path not in seen:
                seen.add(path)
                collected.append(path)
    collected.sort()
    return collected


def export_session_bundle(
    source: str | Path,
    session: str | Path,
    *,
    name: str,
    subfolder: str | Path | None = None,
) -> tuple[Path, EnvironmentBundle]:
    """Export the environment discovered/generated for a harness session.

    The source is copied into the internal bundle because Compose build contexts must survive
    deletion of a hosted executor's repository clone. Customer dotenv files, VCS metadata,
    and caches are excluded. The secret scanner then validates every retained
    byte before the staging directory is atomically promoted.
    """
    from .provision import ProvisionedEnvironment, compose_file, source_fingerprint

    source = Path(source).expanduser().resolve()
    session = Path(session).expanduser().resolve()
    if not source.is_dir():
        raise BundleError(f"bundle_source_missing: {source}")
    if session == source:
        raise BundleError("bundle_session_is_source")
    session.mkdir(parents=True, exist_ok=True)
    # Both are replayed as written and refused at their writers; a session an older kit wrote can
    # still hold a credential in one, which would go out in the bundle.
    from ..providers.secret_shapes import credential_in_replayed_file

    for artifact in ("actors.json", "simulator_prompt.md"):
        origin = session / artifact
        if origin.is_file() and credential_in_replayed_file(
            artifact, origin.read_text(encoding="utf-8", errors="replace")
        ):
            raise BundleError(
                f"bundle_credential_in_artifact: {artifact} holds a credential; "
                "rewrite it with a placeholder"
            )
    final = session / "environment-bundle"
    staging_parent = Path(tempfile.mkdtemp(prefix=".bundle-", dir=session))
    staging = staging_parent / "environment-bundle"
    staged_source = staging / "services" / "source"
    adopted: list[str] = []
    generated: list[str] = []
    try:
        subfolder_path, subfolder_text = _resolve_bundle_subfolder(
            source, session, subfolder
        )
        provisioned = ProvisionedEnvironment.load(session)
        compose: Path | None = None
        if provisioned and provisioned.compose_file:
            compose = Path(provisioned.compose_file)
        if compose is None:
            compose = compose_file(subfolder_path or source)
        if compose is None and subfolder_path is not None:
            compose = compose_file(source)
        source_roots, import_walk_fallback, unparsed_py = _bundle_source_roots(
            source, session, subfolder_path, subfolder_text, compose
        )
        for path in _iter_source_paths(source, source_roots):
            if session.is_relative_to(source) and path.is_relative_to(session):
                continue
            relative = path.relative_to(source)
            if any(part in _COPY_IGNORED for part in relative.parts):
                continue
            if (
                (path.name in _SECRET_FILES and not is_public_npm_config(path))
                or path.name.startswith(".env.")
                and path.name != ".env.example"
            ):
                continue
            target = staged_source / relative
            if path.is_symlink():
                raise BundleError(f"bundle_source_symlink_forbidden: {relative}")
            if path.is_dir():
                target.mkdir(parents=True, exist_ok=True)
            elif path.is_file():
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, target)
                adopted.append((Path("services/source") / relative).as_posix())

        for artifact in (
            "contract.json",
            "sub_goals.json",
            "actors.json",
            "simulator_prompt.md",
            "world.json",
            "world.py",
        ):
            origin = session / artifact
            if not origin.is_file():
                continue
            target = staging / artifact
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(origin, target)
            generated.append(artifact)

        generated_context = (
            _copy_generated_runtime_context(session, staging, generated)
            if provisioned and provisioned.generated_runtime_plan
            else None
        )
        services = list(provisioned.services) if provisioned else []
        capabilities: dict[str, Capability] = {}
        readiness: list[dict[str, Any]] = []
        if provisioned:
            configured = set(provisioned.overrides)
            for endpoint in provisioned.service_endpoints:
                key = (
                    f"{endpoint['service']}_{endpoint['kind']}_"
                    f"{endpoint['container_port']}"
                ).replace("-", "_")
                names = [
                    name
                    for name in endpoint.get("configuration_names", [])
                    if name in configured
                ]
                capabilities[key] = Capability(
                    protocol=CapabilityProtocol(str(endpoint["protocol"])),
                    service=str(endpoint["service"]),
                    container_port=int(endpoint["container_port"]),
                    configuration_name=names[0] if len(names) == 1 else None,
                    metadata={"kind": str(endpoint["kind"])},
                )
                readiness.append(
                    {
                        "capability": key,
                        "path": str(endpoint.get("readiness_path") or "") or None,
                    }
                )
        if compose is None:
            runtime = BundleRuntime(kind=RuntimeKind.EXTERNAL)
        else:
            try:
                document = (
                    Path("services/source") / compose.relative_to(source)
                ).as_posix()
            except ValueError:
                # Managed Compose is generated into the session, not the repository.
                document = "compose.json"
                portable = _portable_managed_compose(
                    compose,
                    source=source,
                    session=session,
                    generated_context=generated_context,
                )
                (staging / document).write_text(
                    json.dumps(portable, indent=2), encoding="utf-8"
                )
                generated.append(document)
            runtime = BundleRuntime(kind=RuntimeKind.COMPOSE, document=document)

        repository = source.name
        commit = None
        job_path = session / "job.json"
        if job_path.is_file():
            try:
                saved_job = json.loads(job_path.read_text(encoding="utf-8"))
                saved_source = saved_job.get("source") or {}
                repository = str(saved_source.get("repository") or repository)
                commit = saved_source.get("commit_sha") or None
            except (OSError, json.JSONDecodeError, AttributeError):
                # The source digest still gives exact provenance for legacy/local sessions.
                pass

        raw = {
            "schema_version": BUNDLE_SCHEMA_VERSION,
            "name": name,
            "digest": "sha256:" + "0" * 64,
            "runtime": runtime.model_dump(mode="json"),
            "services": services,
            "capabilities": {
                key: value.model_dump(mode="json", exclude_none=True)
                for key, value in capabilities.items()
            },
            "readiness": readiness,
            "provenance": {
                "source_kind": "repository",
                "repository": repository,
                "commit": commit,
                "source_digest": (
                    source_fingerprint(staged_source)
                    if subfolder_path is not None and staged_source.is_dir()
                    else source_fingerprint(source, exclude=session)
                ),
                "adopted_files": adopted,
                "generated_files": generated,
                "import_walk_fallback": import_walk_fallback,
                "unparsed_python_files": unparsed_py,
            },
        }
        # Freeze the provisioning decision inside the sealed payload. This plan excludes
        # ephemeral ports/project names and resolved values, so equal admitted inputs produce
        # an equal plan digest across retries and execution providers.
        from .environment_plan import (
            ENVIRONMENT_PLAN_FILE,
            PlanSource,
            create_environment_plan,
            write_environment_plan,
        )

        plan = create_environment_plan(
            source=PlanSource(
                kind="repository",
                repository=repository,
                commit_sha=commit,
                source_digest=str(raw["provenance"]["source_digest"]),
            ),
            runtime=runtime,
            services=services,
            capabilities=capabilities,
            readiness=[ReadinessProbe.model_validate(item) for item in readiness],
            metadata={
                "managed": bool(provisioned and provisioned.managed),
                "generated_runtime_fingerprint": (
                    provisioned.runtime_fingerprint if provisioned else ""
                ),
            },
        )
        write_environment_plan(staging, plan)
        generated.append(ENVIRONMENT_PLAN_FILE)
        raw["provenance"]["generated_files"] = generated
        raw["metadata"] = {"environment_plan_digest": plan.digest}
        seal_bundle(staging, raw)
        if final.exists():
            shutil.rmtree(final)
        staging.replace(final)
        return final, load_bundle(final)
    except Exception:
        shutil.rmtree(staging_parent, ignore_errors=True)
        raise
    finally:
        if staging_parent.exists():
            shutil.rmtree(staging_parent, ignore_errors=True)


__all__ = [
    "BUNDLE_MANIFEST",
    "BUNDLE_SCHEMA_VERSION",
    "BundleError",
    "BundleFile",
    "BundleProvenance",
    "BundleRuntime",
    "Capability",
    "CapabilityProtocol",
    "EnvironmentBundle",
    "ReadinessProbe",
    "RuntimeKind",
    "load_bundle",
    "export_session_bundle",
    "seal_bundle",
]
