"""`agent-learn doctor`: kept free of harness imports so it runs offline."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from enum import Enum
from pathlib import Path
from typing import Any, Dict, List, Optional


class _DoctorRequirementKind(str, Enum):
    EXTRA = "extra"
    BINARY = "binary"


class _DoctorSignal(str, Enum):
    POSTGRES = "postgres"
    REDIS = "redis"
    RABBITMQ = "rabbitmq"
    RETRO_SYNTHESIS_WORLD = "retro_synthesis_world"
    CORPUS = "corpus"
    ENV_SERVE = "alk env serve"
    PLATFORM = "platform"


class _DoctorExecutionTarget(str, Enum):
    LOCAL = "local"
    PLATFORM = "platform"


class _DoctorEnvCommand(str, Enum):
    SERVE = "serve"
    PUSH = "push"
    PULL = "pull"
    FORK = "fork"


_DOCTOR_REQUIREMENTS: tuple[tuple[_DoctorSignal, _DoctorRequirementKind, str, tuple[str, ...], str], ...] = (
    (_DoctorSignal.POSTGRES, _DoctorRequirementKind.EXTRA, "harness-stores", ("psycopg",), "pip install 'agent-learning-kit[harness-stores]'"),
    (_DoctorSignal.POSTGRES, _DoctorRequirementKind.BINARY, "postgres", ("postgres",), "install PostgreSQL (e.g. brew install postgresql) and add postgres to PATH"),
    (_DoctorSignal.POSTGRES, _DoctorRequirementKind.BINARY, "initdb", ("initdb",), "install PostgreSQL (e.g. brew install postgresql) and add initdb to PATH"),
    (_DoctorSignal.REDIS, _DoctorRequirementKind.BINARY, "redis-server", ("redis-server",), "install Redis (e.g. brew install redis) and add redis-server to PATH"),
    (_DoctorSignal.RABBITMQ, _DoctorRequirementKind.BINARY, "rabbitmq-server", ("rabbitmq-server",), "install RabbitMQ (e.g. brew install rabbitmq) and add rabbitmq-server to PATH"),
    (_DoctorSignal.RETRO_SYNTHESIS_WORLD, _DoctorRequirementKind.EXTRA, "bench-chem", ("rdkit",), "pip install 'agent-learning-kit[bench-chem]'"),
    (_DoctorSignal.CORPUS, _DoctorRequirementKind.EXTRA, "corpora", ("pyarrow", "numpy", "PIL"), "pip install 'agent-learning-kit[corpora]'"),
    (_DoctorSignal.ENV_SERVE, _DoctorRequirementKind.EXTRA, "env", ("fastapi", "uvicorn"), "pip install 'agent-learning-kit[env]'"),
    (_DoctorSignal.PLATFORM, _DoctorRequirementKind.EXTRA, "platform", ("fi.platform",), "pip install 'agent-learning-kit[platform]'"),
)

_DOCTOR_SKIP_DIRS = frozenset({
    ".git", ".hg", ".svn", ".venv", "venv", "node_modules", "__pycache__",
    ".mypy_cache", ".pytest_cache", ".ruff_cache", ".tox", ".eggs", "dist", "build", "runs",
})
_DOCTOR_POSTGRES_PYTHON_DEPS = frozenset({
    "psycopg", "psycopg2", "psycopg2-binary", "psycopg-binary", "psycopg-c",
    "psycopg-pool", "asyncpg", "pg8000", "aiopg", "py-postgresql",
})
_DOCTOR_POSTGRES_NODE_DEPS = frozenset({
    "pg", "postgres", "pg-native", "pg-pool", "pg-promise",
    "slonik", "@vercel/postgres", "@neondatabase/serverless",
})
_DOCTOR_JSON_MANIFEST_NAMES = frozenset({
    "environment.json", "manifest.json", "release.json", "suite.json",
    "world.json", "config.json", "bundle.json",
})
_DOCTOR_MANAGED_ENGINE_SIGNALS = {
    "postgres": _DoctorSignal.POSTGRES,
    "redis": _DoctorSignal.REDIS,
    "rabbitmq": _DoctorSignal.RABBITMQ,
}
_DOCTOR_COMPOSE_RULES: tuple[tuple[_DoctorSignal, tuple[str, ...], tuple[str, ...], tuple[str, ...]], ...] = (
    (_DoctorSignal.POSTGRES, ("postgres", "postgis", "pgvector", "timescaledb"), ("postgres", "postgresql", "pg", "pgdb"), ("pgadmin",)),
    (_DoctorSignal.REDIS, ("redis", "valkey"), ("redis", "valkey"), ("redis-commander", "redisinsight")),
    (_DoctorSignal.RABBITMQ, ("rabbitmq",), ("rabbitmq",), ()),
)


def _doctor_module_available(module_name: str) -> bool:
    import importlib.util

    try:
        return importlib.util.find_spec(module_name) is not None
    except (ImportError, ValueError):
        return False


def _doctor_load_toml(file_path: Path) -> Optional[Mapping[str, Any]]:
    try:
        import tomllib
    except ModuleNotFoundError:  # pragma: no cover
        import tomli as tomllib  # type: ignore[no-redef]
    try:
        loaded = tomllib.loads(file_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return loaded if isinstance(loaded, Mapping) else None


def _doctor_load_json(file_path: Path) -> Optional[Mapping[str, Any]]:
    try:
        loaded = json.loads(file_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return loaded if isinstance(loaded, Mapping) else None


def _doctor_extract_python_dep_name(requirement_line: str) -> str:
    import re

    stripped = requirement_line.strip()
    if not stripped or stripped.startswith(("#", "-")):
        return ""
    match = re.match(r"^([A-Za-z0-9][A-Za-z0-9._-]*)", stripped)
    return re.sub(r"[._]+", "-", match.group(1).lower()) if match else ""


def _doctor_has_nested_value(node: Any, key: str, expected: str) -> bool:
    stack: List[Any] = [node]
    while stack:
        current = stack.pop()
        if isinstance(current, Mapping):
            if current.get(key) == expected:
                return True
            stack.extend(current.values())
        elif isinstance(current, list):
            stack.extend(current)
    return False


def _doctor_scan_compose(
    file_path: Path,
    relative_label: str,
    record: Callable[[_DoctorSignal, str], None],
) -> None:
    import yaml

    try:
        document = yaml.safe_load(file_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return
    services = document.get("services") if isinstance(document, Mapping) else None
    if not isinstance(services, Mapping):
        return
    for service_name, service_config in services.items():
        name_lower = str(service_name).lower()
        image_lower = str(service_config.get("image") or "").lower() if isinstance(service_config, Mapping) else ""
        for doctor_signal, image_tokens, name_tokens, exclusions in _DOCTOR_COMPOSE_RULES:
            if any(excluded in name_lower or excluded in image_lower for excluded in exclusions):
                continue
            name_prefixes = tuple(f"{token}{sep}" for token in name_tokens for sep in ("-", "_"))
            if (
                any(token in image_lower for token in image_tokens)
                or name_lower in name_tokens
                or name_lower.startswith(name_prefixes)
            ):
                record(doctor_signal, relative_label)


def _doctor_has_postgres_dep(file_path: Path, filename_lower: str) -> bool:
    if filename_lower == "pyproject.toml":
        document = _doctor_load_toml(file_path)
        if not document:
            return False
        raw_deps: List[str] = []
        project = document.get("project")
        if isinstance(project, Mapping) and isinstance(project.get("dependencies"), list):
            raw_deps.extend(str(item) for item in project["dependencies"])
        poetry = document.get("tool", {}).get("poetry") if isinstance(document.get("tool"), Mapping) else None
        if isinstance(poetry, Mapping) and isinstance(poetry.get("dependencies"), Mapping):
            raw_deps.extend(str(name) for name in poetry["dependencies"])
        return any(_doctor_extract_python_dep_name(item) in _DOCTOR_POSTGRES_PYTHON_DEPS for item in raw_deps)

    if filename_lower.startswith("requirements") and filename_lower.endswith((".txt", ".in")):
        try:
            lines = file_path.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeDecodeError):
            return False
        return any(_doctor_extract_python_dep_name(line) in _DOCTOR_POSTGRES_PYTHON_DEPS for line in lines)

    if filename_lower == "pipfile":
        document = _doctor_load_toml(file_path)
        packages = document.get("packages") if document else None
        return isinstance(packages, Mapping) and any(
            _doctor_extract_python_dep_name(str(name)) in _DOCTOR_POSTGRES_PYTHON_DEPS for name in packages
        )

    if filename_lower == "setup.cfg":
        import configparser

        parser = configparser.ConfigParser()
        try:
            parser.read(file_path, encoding="utf-8")
        except (OSError, UnicodeDecodeError, configparser.Error):
            return False
        return any(
            _doctor_extract_python_dep_name(line) in _DOCTOR_POSTGRES_PYTHON_DEPS
            for line in parser.get("options", "install_requires", fallback="").splitlines()
        )

    if filename_lower == "setup.py":
        import re

        try:
            source_text = file_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return False
        return any(
            _doctor_extract_python_dep_name(spec) in _DOCTOR_POSTGRES_PYTHON_DEPS
            for spec in re.findall(r"""["']([^"'\n]{1,120})["']""", source_text)
        )

    if filename_lower == "package.json":
        document = _doctor_load_json(file_path)
        if not document:
            return False
        return any(
            isinstance(document.get(section), Mapping)
            and any(str(name).lower() in _DOCTOR_POSTGRES_NODE_DEPS for name in document[section])
            for section in ("dependencies", "devDependencies")
        )
    return False


def _doctor_scan_manifests(
    file_path: Path,
    filename_lower: str,
    relative_label: str,
    record: Callable[[_DoctorSignal, str], None],
) -> None:
    if filename_lower == "alk-env.toml":
        record(_DoctorSignal.ENV_SERVE, relative_label)
        document = _doctor_load_toml(file_path)
        if not document:
            return
        if _doctor_has_nested_value(document, "world_runtime", "retro_synthesis_world"):
            record(_DoctorSignal.RETRO_SYNTHESIS_WORLD, relative_label)
        if document.get("kind") == "corpus":
            record(_DoctorSignal.CORPUS, relative_label)
        if isinstance(document.get("base"), Mapping) and document["base"]:
            record(_DoctorSignal.PLATFORM, relative_label)
        return

    if filename_lower == "corpus.json":
        record(_DoctorSignal.CORPUS, relative_label)
        return

    if filename_lower == "futureagi.json":
        document = _doctor_load_json(file_path)
        if document and (
            document.get("on") == _DoctorExecutionTarget.PLATFORM.value
            or document.get("execution") == _DoctorExecutionTarget.PLATFORM.value
            or document.get("platform") is True
        ):
            record(_DoctorSignal.PLATFORM, relative_label)
        return

    if filename_lower in _DOCTOR_JSON_MANIFEST_NAMES:
        document = _doctor_load_json(file_path)
        if not document:
            return
        if _doctor_has_nested_value(document, "world_runtime", "retro_synthesis_world"):
            record(_DoctorSignal.RETRO_SYNTHESIS_WORLD, relative_label)
        if document.get("kind") == "corpus":
            record(_DoctorSignal.CORPUS, relative_label)
        processes = document.get("processes")
        if isinstance(processes, list):
            for process in processes:
                if isinstance(process, Mapping) and process.get("kind") == "managed":
                    engine_signal = _DOCTOR_MANAGED_ENGINE_SIGNALS.get(str(process.get("engine") or "").lower())
                    if engine_signal is not None:
                        record(engine_signal, relative_label)


def inspect_path_requirements(
    path: Optional[Path] = None,
    *,
    on_platform: bool = False,
    commands: Sequence[str] = (),
) -> Dict[str, Any]:
    """Inspect a directory and invocation flags for missing extras and host binaries."""
    signals: Dict[_DoctorSignal, List[str]] = {}

    def record(doctor_signal: _DoctorSignal, source: str) -> None:
        evidence = signals.setdefault(doctor_signal, [])
        if source not in evidence:
            evidence.append(source)

    resolved_path: Optional[Path] = None
    if path is not None:
        resolved_path = path.expanduser().resolve()
        for current_dir, dirnames, filenames in os.walk(resolved_path, topdown=True, followlinks=False):
            current_path = Path(current_dir)
            if len(current_path.relative_to(resolved_path).parts) >= 3:
                dirnames.clear()
            else:
                dirnames[:] = sorted(
                    name for name in dirnames if name not in _DOCTOR_SKIP_DIRS and not name.startswith(".")
                )
            for filename in sorted(filenames):
                file_path = current_path / filename
                filename_lower = filename.lower()
                relative_label = file_path.relative_to(resolved_path).as_posix()
                if filename_lower.startswith(("compose.", "docker-compose.")) and filename_lower.endswith((".yml", ".yaml")):
                    _doctor_scan_compose(file_path, relative_label, record)
                else:
                    if _doctor_has_postgres_dep(file_path, filename_lower):
                        record(_DoctorSignal.POSTGRES, relative_label)
                    _doctor_scan_manifests(file_path, filename_lower, relative_label, record)

    if on_platform:
        record(_DoctorSignal.PLATFORM, "--on platform")
    for command_name in commands:
        if command_name == _DoctorEnvCommand.SERVE.value:
            record(_DoctorSignal.ENV_SERVE, "alk env serve")
        elif command_name in {
            _DoctorEnvCommand.PUSH.value,
            _DoctorEnvCommand.PULL.value,
            _DoctorEnvCommand.FORK.value,
        }:
            record(_DoctorSignal.PLATFORM, f"alk env {command_name}")

    gaps: List[Dict[str, Any]] = []
    for doctor_signal, kind, need, targets, hint in _DOCTOR_REQUIREMENTS:
        if doctor_signal not in signals:
            continue
        if kind is _DoctorRequirementKind.EXTRA:
            missing = [
                module_name
                for module_name in targets
                if not _doctor_module_available(module_name)
            ]
        elif doctor_signal is _DoctorSignal.POSTGRES:
            from fi.alk.harness import process_runtime

            missing = [
                binary_name
                for binary_name in targets
                if shutil.which(process_runtime._resolve_postgres_binary(binary_name)) is None
            ]
        else:
            missing = [
                binary_name for binary_name in targets if shutil.which(binary_name) is None
            ]
        if missing:
            gaps.append({
                "signal": doctor_signal.value,
                "kind": kind.value,
                "need": need,
                "missing": missing,
                "hint": hint,
                "evidence": signals[doctor_signal],
            })

    return {
        "status": "failed" if gaps else "passed",
        "exit_code": 1 if gaps else 0,
        "path": str(resolved_path) if resolved_path is not None else None,
        "signals": [doctor_signal.value for doctor_signal in signals],
        "gaps": gaps,
    }


_HOST_STORE_BINARIES: tuple[tuple[str, str], ...] = (
    (
        "postgres",
        "Install PostgreSQL (`brew install postgresql` or `apt install postgresql`).",
    ),
    (
        "initdb",
        "Ensure PostgreSQL server binaries (including `initdb`) are on PATH.",
    ),
    (
        "redis-server",
        "Install Redis (e.g. `brew install redis` or `apt-get install redis-server`).",
    ),
)


def _check_host_store_binaries() -> dict[str, dict[str, Any]]:
    checks: dict[str, dict[str, Any]] = {}
    for binary, hint in _HOST_STORE_BINARIES:
        resolved = shutil.which(binary)
        entry: dict[str, Any] = {
            "available": resolved is not None,
            "path": resolved,
        }
        if resolved is None:
            entry["install_hint"] = hint
        checks[binary] = entry
    return checks


def _check_docker_bind_mount(agent_path: Path | None) -> dict[str, Any]:
    docker_bin = shutil.which("docker")
    if agent_path is None:
        return {
            "status": "skipped",
            "docker_available": docker_bin is not None,
            "reason": "pass --agent-path to verify Docker bind-mount access",
        }
    target = agent_path.expanduser().resolve()
    if not target.exists():
        return {
            "status": "failed",
            "docker_available": docker_bin is not None,
            "path": str(target),
            "error": f"agent path does not exist: {target}",
        }
    if docker_bin is None:
        return {
            "status": "failed",
            "docker_available": False,
            "path": str(target),
            "error": "docker is not on PATH",
        }
    try:
        probe = subprocess.run(
            [
                docker_bin,
                "run",
                "--rm",
                "--mount",
                f"type=bind,source={target},target=/alk-check,readonly",
                "alpine:3.20",
                "test",
                "-r",
                "/alk-check",
            ],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {
            "status": "failed",
            "docker_available": True,
            "path": str(target),
            "error": str(exc),
        }
    if probe.returncode == 0:
        return {
            "status": "passed",
            "docker_available": True,
            "path": str(target),
        }
    detail = (probe.stderr or probe.stdout or "").strip() or f"exit {probe.returncode}"
    return {
        "status": "failed",
        "docker_available": True,
        "path": str(target),
        "error": f"Docker could not bind-mount {target}: {detail}",
    }


def _check_stray_containers(
    *, probe: bool = False, cleanup: bool = False
) -> dict[str, Any]:
    if not probe and not cleanup:
        return {
            "status": "skipped",
            "running": [],
            "removed": [],
            "reason": (
                "pass --strict-local, --agent-path, or --cleanup-strays to "
                "inspect stray alk-store-* containers"
            ),
        }
    if shutil.which("docker") is None:
        return {"status": "skipped", "running": [], "removed": []}
    from fi.alk.harness.world.stores import container as store_containers

    try:
        found = store_containers.strays()
        if cleanup and found:
            removed = store_containers.cleanup_strays(found)
            return {
                "status": "cleaned",
                "running": [],
                "removed": removed,
            }
        result: dict[str, Any] = {
            "status": "warning" if found else "clean",
            "running": found,
            "removed": [],
        }
        if found:
            result["hint"] = (
                "Run `agent-learn doctor --cleanup-strays` to remove stray "
                "alk-store-* containers."
            )
        return result
    except Exception as exc:  # noqa: BLE001 - doctor reports diagnostics only
        return {
            "status": "unavailable",
            "running": [],
            "removed": [],
            "error": str(exc),
        }


def _local_runtime_checks(
    *,
    agent_path: Path | None = None,
    cleanup_strays: bool = False,
    probe_strays: bool = False,
) -> dict[str, Any]:
    host_binaries = _check_host_store_binaries()
    docker_bind = _check_docker_bind_mount(agent_path)
    stray_info = _check_stray_containers(
        probe=probe_strays or agent_path is not None,
        cleanup=cleanup_strays,
    )
    missing_binaries = [
        name for name, info in host_binaries.items() if not info["available"]
    ]
    local_ok = not missing_binaries and docker_bind.get("status") != "failed"
    return {
        "status": "passed" if local_ok else "warning",
        "host_binaries": host_binaries,
        "missing_host_binaries": missing_binaries,
        "docker_bind_mount": docker_bind,
        "stray_containers": stray_info,
    }


def _emit_doctor_payload(payload: Dict[str, Any], parsed: argparse.Namespace) -> None:
    if parsed.output:
        output_path = Path(parsed.output).expanduser().resolve()
        output_path.parent.mkdir(parents=True, exist_ok=True)
        payload.setdefault("outputs_written", []).append(str(output_path))
        output_path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    if not parsed.quiet:
        print(json.dumps(payload, indent=2, sort_keys=True))


def doctor_cli(args: Sequence[str] = ()) -> int:
    parser = argparse.ArgumentParser(
        prog="agent-learn doctor",
        description="Verify the Agent Learning Kit trinity consolidation boundary.",
    )
    parser.add_argument(
        "--path",
        default=None,
        help="Inspect a source or environment directory for missing extras and host binaries.",
    )
    parser.add_argument(
        "--on",
        choices=[target.value for target in _DoctorExecutionTarget],
        default=None,
        help="Target execution mode to check requirements for.",
    )
    parser.add_argument(
        "--command",
        action="append",
        choices=[command.value for command in _DoctorEnvCommand],
        default=[],
        help="Check requirements for specific alk env commands.",
    )
    parser.add_argument(
        "-o",
        "--output",
        default=None,
        help="Write the doctor status JSON payload to this path.",
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="Do not print the status payload to stdout.",
    )
    parser.add_argument(
        "--agent-path",
        default=None,
        help="Optional agent folder to verify Docker bind-mount access.",
    )
    parser.add_argument(
        "--cleanup-strays",
        action="store_true",
        help="Force-remove any stray alk-store-* containers left by prior runs.",
    )
    parser.add_argument(
        "--strict-local",
        action="store_true",
        help=(
            "Return non-zero if local runtime checks (host postgres/initdb/"
            "redis-server or --agent-path Docker bind-mount) fail."
        ),
    )
    parsed = parser.parse_args(list(args))

    on_platform = parsed.on == _DoctorExecutionTarget.PLATFORM.value
    if parsed.path is not None or on_platform or parsed.command:
        target_path: Optional[Path] = None
        if parsed.path is not None:
            target_path = Path(parsed.path).expanduser()
            if not target_path.is_dir():
                print(
                    f"doctor: path does not exist or is not a directory: {parsed.path}",
                    file=sys.stderr,
                )
                return 2
        payload = inspect_path_requirements(
            target_path,
            on_platform=on_platform,
            commands=parsed.command,
        )
        _emit_doctor_payload(payload, parsed)
        gaps = payload["gaps"]
        if gaps:
            print(f"doctor: failed — {len(gaps)} missing requirement(s):", file=sys.stderr)
            for gap in gaps:
                print(f"  - {gap['need']} ({gap['signal']}): {gap['hint']}", file=sys.stderr)
            return 1
        print("doctor: passed — all detected requirements are available", file=sys.stderr)
        return 0

    from fi.alk import trinity

    payload = trinity.trinity_status()
    local_runtime = _local_runtime_checks(
        agent_path=Path(parsed.agent_path) if parsed.agent_path else None,
        cleanup_strays=bool(parsed.cleanup_strays),
        probe_strays=bool(parsed.strict_local),
    )
    payload["local_runtime"] = local_runtime
    _emit_doctor_payload(payload, parsed)
    summary = payload.get("summary") or {}
    status = str(payload.get("status", "unknown"))
    missing_public = len(summary.get("missing_public_modules") or [])
    missing_engine = len(summary.get("missing_engine_modules") or [])
    print(
        f"doctor: {status} — "
        f"missing public modules: {missing_public}, "
        f"missing engine modules: {missing_engine}",
        file=sys.stderr,
    )
    if status != "passed":
        return int(payload.get("exit_code") or 1)
    if parsed.strict_local and local_runtime["status"] != "passed":
        return 1
    return 0
