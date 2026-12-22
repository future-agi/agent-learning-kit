"""Benchmark runner hosting sealed ``python_wheel`` environment packages over ORS.

``PackageTaskRunner`` implements :class:`fi.alk.bench.runner_protocol.BenchmarkRunnerProtocol`
so any sealed ``python_wheel`` release built by ``envkit/certify.py`` is served directly by
``fi.alk.harness.bench_releases.BenchReleases`` with zero new routes or ``Releases`` classes.

Package code runs exclusively inside ``envkit/host.py``'s isolated children (world child without
withheld files and with empty ``task.private``; verifier child strictly after the world child is
dead). Verifier evidence flows through :class:`fi.alk.bench.world_observation.WorldObservation`
and :func:`fi.alk.bench.runner_protocol.build_trusted_verdict`, and any unmeasured, crashed,
timed-out, or malformed verifier result maps to ``grading_status == "ungraded"`` with
``reward = None``.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Final, Literal

from pydantic import ValidationError

from fi.alk.bench._errors import BenchError
from fi.alk.bench.runner_protocol import (
    RUNNER_KIND_ENV_PACKAGE,
    WORLD_RUNTIME_ENV_PACKAGE,
    BenchmarkTaskSpec,
    EpisodeStepResult,
    build_trusted_verdict,
    register_benchmark_runner,
)
from fi.alk.bench.tau_world_sealing import (
    _EXECUTABLE_WORLD_SUFFIXES,
    _attach_world_checksums,
    _resolve_unpacked_release_dirs,
    _verify_sealed_release_integrity,
    safe_task_slug,
)
from fi.alk.bench.world_observation import WorldObservation
from fi.alk.extensions.contracts import FinishedRun, Task, ToolCall, ToolSpec
from fi.alk.harness.releases import (
    ENVIRONMENT_MANIFEST,
    SUITE_MANIFEST,
    TOOLS,
    _benchmark_release_digest,
)
from fi.alk.harness.suite_splits import dump_splits
from fi.alk.splits import TEST, TRAIN

from .host import (
    DEFAULT_VERIFY_TIMEOUT_SECONDS,
    MAX_UNPACKED_PACKAGE_BYTES,
    ChildTimeoutError,
    GradingStatus,
    IsolationError,
    LifecycleError,
    PackageChildError,
    PackageHost,
    PackageHostError,
    PackagePayload,
    ToolInvocationError,
    VerificationOutcome,
    WorldChild,
    strip_task_private,
)
from .manifest import (
    MANIFEST_FILENAME,
    EnvPackageManifest,
    ManifestError,
    PackageKind,
    load_manifest_toml,
)
from .package import PackageSizeError

__all__ = [
    "GRADER_KIND_ENV_PACKAGE",
    "SOURCE_MODE_SEALED_RELEASE",
    "VERIFICATION_MODE_ENV_PACKAGE",
    "PackageEpisode",
    "PackageTaskRunner",
]

GRADER_KIND_ENV_PACKAGE: Final[str] = "env_package_verifier"
VERIFICATION_MODE_ENV_PACKAGE: Final[str] = "sealed_env_package"
SOURCE_MODE_SEALED_RELEASE: Final[str] = "sealed_release"

_VALID_SPLITS: Final[frozenset[str]] = frozenset({"train", "validation", "test"})
_SLUG_SAFE_RE: Final[re.Pattern[str]] = re.compile(r"[^a-z0-9_]+")


def _slug_from_package_name(package_name: str) -> str:
    leaf = package_name.rsplit("/", 1)[-1]
    cleaned = _SLUG_SAFE_RE.sub("_", leaf.lower().replace("-", "_")).strip("_")
    if not cleaned or not cleaned[0].isalpha():
        return f"env_{cleaned}" if cleaned else "env_package"
    return cleaned


def _tool_spec_to_openai(spec: ToolSpec | Mapping[str, Any]) -> dict[str, Any]:
    if isinstance(spec, ToolSpec):
        name = spec.name
        description = spec.description
        parameters = copy.deepcopy(dict(spec.parameters))
    elif isinstance(spec.get("function"), Mapping):
        return copy.deepcopy(dict(spec))
    else:
        name = str(spec["name"])
        description = str(spec.get("description") or "")
        raw_params = spec.get("parameters")
        parameters = (
            copy.deepcopy(dict(raw_params))
            if isinstance(raw_params, Mapping)
            else {"type": "object", "properties": {}}
        )
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": parameters,
        },
    }


def _read_json_file(path: Path, *, label: str) -> dict[str, Any]:
    if path.is_symlink():
        raise BenchError(f"{label} must not be a symlink: {path}")
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise BenchError(f"invalid {label} at {path}: {exc}") from exc
    if not isinstance(parsed, Mapping):
        raise BenchError(f"{label} must be a JSON object: {path}")
    return dict(parsed)


def _verify_release_manifest(
    root: Path,
    manifest_filename: str,
    *,
    check_world_executables: bool,
) -> dict[str, Any] | None:
    """Verify ``environment.json`` or ``suite.json`` digest and file hashes when present."""
    manifest_path = root / manifest_filename
    if not manifest_path.exists():
        return None
    manifest_data = _read_json_file(manifest_path, label=manifest_filename)
    files = manifest_data.get("files")
    declared_digest = manifest_data.get("digest")

    if isinstance(declared_digest, str) and declared_digest:
        computed = _benchmark_release_digest(manifest_data)
        if computed != declared_digest:
            raise BenchError(
                f"sealed {manifest_filename} digest mismatch: "
                f"expected {declared_digest}, got {computed}"
            )

    if files is None:
        return manifest_data
    if not isinstance(files, list):
        raise BenchError(f"sealed {manifest_filename} 'files' must be a list")

    root_resolved = root.resolve()
    listed_paths: set[str] = set()
    for entry in files:
        if not isinstance(entry, Mapping):
            raise BenchError(f"invalid file record in {manifest_filename}")
        rel_path = entry.get("path")
        expected_sha = entry.get("sha256")
        if not isinstance(rel_path, str) or not rel_path:
            raise BenchError(f"invalid file path in {manifest_filename}: {rel_path!r}")
        if not isinstance(expected_sha, str) or not expected_sha:
            raise BenchError(f"missing sha256 for {rel_path!r} in {manifest_filename}")
        candidate = root / rel_path
        if candidate.is_symlink():
            raise BenchError(f"sealed release file is a symlink: {rel_path!r}")
        resolved = candidate.resolve()
        try:
            resolved.relative_to(root_resolved)
        except ValueError as exc:
            raise BenchError(
                f"sealed release file escapes bundle root: {rel_path!r}"
            ) from exc
        if not resolved.is_file():
            raise BenchError(f"sealed release file missing: {rel_path!r}")
        raw_bytes = resolved.read_bytes()
        expected_hex = expected_sha.lower().removeprefix("sha256:")
        actual_hex = hashlib.sha256(raw_bytes).hexdigest()
        if actual_hex != expected_hex:
            raise BenchError(
                f"sealed release file checksum mismatch for {rel_path!r}: "
                f"expected {expected_hex}, got {actual_hex}"
            )
        declared_size = entry.get("size")
        if isinstance(declared_size, int) and not isinstance(declared_size, bool):
            if len(raw_bytes) != declared_size:
                raise BenchError(
                    f"sealed release file size mismatch for {rel_path!r}: "
                    f"expected {declared_size}, got {len(raw_bytes)}"
                )
        listed_paths.add(rel_path)

    if check_world_executables:
        world_dir = root / "world"
        if world_dir.is_dir():
            for candidate in world_dir.rglob("*"):
                rel_parts = candidate.relative_to(root).parts
                if "__pycache__" in rel_parts:
                    raise BenchError(
                        f"forbidden __pycache__ directory found inside sealed world: "
                        f"{candidate.relative_to(root).as_posix()!r}"
                    )
                if candidate.is_symlink():
                    raise BenchError(
                        f"symlink found inside sealed world: "
                        f"{candidate.relative_to(root).as_posix()!r}"
                    )
                if (
                    candidate.is_file()
                    and candidate.suffix.lower() in _EXECUTABLE_WORLD_SUFFIXES
                ):
                    rel_code = candidate.relative_to(root).as_posix()
                    if rel_code not in listed_paths:
                        raise BenchError(
                            f"unlisted executable/code file found inside sealed world: {rel_code!r}"
                        )
    return manifest_data


def _verify_env_package_integrity(env_root: Path) -> dict[str, Any] | None:
    """Verify sealed environment integrity via ``environment.json`` and/or ``manifest_checksums.json``."""
    has_checksums = (env_root / "world" / "manifest_checksums.json").is_file()
    if has_checksums:
        _verify_sealed_release_integrity(env_root)

    env_manifest = _verify_release_manifest(
        env_root,
        ENVIRONMENT_MANIFEST,
        check_world_executables=True,
    )
    has_manifest_files = (
        env_manifest is not None
        and isinstance(env_manifest.get("files"), list)
        and len(env_manifest["files"]) > 0
    )

    if not has_checksums and not has_manifest_files:
        _verify_sealed_release_integrity(env_root)

    return env_manifest


def _read_package_tree(package_dir: Path, *, label: str) -> dict[str, bytes]:
    if package_dir.is_symlink() or not package_dir.is_dir():
        raise BenchError(f"sealed release is missing {label} directory: {package_dir}")
    root_resolved = package_dir.resolve()
    files: dict[str, bytes] = {}
    total_bytes = 0
    for candidate in sorted(package_dir.rglob("*")):
        rel_parts = candidate.relative_to(package_dir).parts
        if "__pycache__" in rel_parts:
            raise BenchError(f"forbidden __pycache__ inside {label}: {candidate}")
        if candidate.is_symlink():
            raise BenchError(f"symlink not allowed inside {label}: {candidate}")
        if not candidate.is_file():
            continue
        resolved = candidate.resolve()
        try:
            resolved.relative_to(root_resolved)
        except ValueError as exc:
            raise BenchError(f"file escapes {label} directory: {candidate}") from exc
        raw = resolved.read_bytes()
        total_bytes += len(raw)
        if total_bytes > MAX_UNPACKED_PACKAGE_BYTES:
            raise BenchError(
                f"{label} unpacked size ({total_bytes} bytes) exceeds limit "
                f"({MAX_UNPACKED_PACKAGE_BYTES} bytes)"
            )
        files[candidate.relative_to(package_dir).as_posix()] = raw
    return files


def _parse_agent_scenario(payload: Mapping[str, Any], *, default_max_turns: int) -> Task:
    raw_id = payload.get("id")
    if raw_id is None:
        raw_id = payload.get("task_id")
    task_id = str(raw_id or "").strip()
    if not task_id:
        raise BenchError("sealed scenario.json is missing required 'id' / 'task_id'")
    raw_split = str(payload.get("split") or "test").strip()
    if raw_split not in _VALID_SPLITS:
        raise BenchError(f"invalid split {raw_split!r} for task {task_id!r}")
    split: Literal["train", "validation", "test"] = raw_split  # type: ignore[assignment]
    prompt = str(payload.get("prompt") or "")
    raw_data = payload.get("data")
    data = copy.deepcopy(dict(raw_data)) if isinstance(raw_data, Mapping) else {}
    raw_max_turns = payload.get("max_turns")
    max_turns = (
        raw_max_turns
        if isinstance(raw_max_turns, int)
        and not isinstance(raw_max_turns, bool)
        and raw_max_turns >= 1
        else default_max_turns
    )
    return Task(
        id=task_id,
        split=split,
        prompt=prompt,
        data=data,
        private={},
        max_turns=max_turns,
    )


def _load_scenarios_from_dir(
    root: Path,
    *,
    default_max_turns: int,
    suite_manifest: Mapping[str, Any] | None = None,
) -> dict[str, Task]:
    tasks: dict[str, Task] = {}
    ordered_paths: list[Path] = []
    seen_paths: set[Path] = set()
    root_resolved = root.resolve()

    def _safe_add(path: Path) -> None:
        if path.is_symlink() or not path.is_file():
            return
        resolved = path.resolve()
        try:
            resolved.relative_to(root_resolved)
        except ValueError as exc:
            raise BenchError(f"scenario file escapes release root: {path}") from exc
        if resolved not in seen_paths:
            seen_paths.add(resolved)
            ordered_paths.append(resolved)

    if suite_manifest is not None and isinstance(suite_manifest.get("scenarios"), list):
        for entry in suite_manifest["scenarios"]:
            if isinstance(entry, Mapping) and isinstance(entry.get("path"), str):
                _safe_add(root / entry["path"] / "scenario.json")

    scenarios_dir = root / "scenarios"
    if scenarios_dir.is_dir() and not scenarios_dir.is_symlink():
        for scenario_file in sorted(scenarios_dir.glob("*/scenario.json")):
            _safe_add(scenario_file)

    for scenario_file in ordered_paths:
        payload = _read_json_file(scenario_file, label="scenario.json")
        task = _parse_agent_scenario(payload, default_max_turns=default_max_turns)
        tasks[task.id] = task

    return tasks


def _load_verifier_private(suite_root: Path) -> dict[str, dict[str, Any]]:
    private_by_id: dict[str, dict[str, Any]] = {}
    verifier_dir = suite_root / "verifier" / "scenarios"
    if not verifier_dir.is_dir() or verifier_dir.is_symlink():
        return private_by_id
    suite_resolved = suite_root.resolve()
    for verifier_file in sorted(verifier_dir.glob("*.json")):
        if verifier_file.name == "index.json":
            continue
        if verifier_file.is_symlink():
            raise BenchError(f"verifier scenario file is a symlink: {verifier_file}")
        resolved = verifier_file.resolve()
        try:
            resolved.relative_to(suite_resolved)
        except ValueError as exc:
            raise BenchError(
                f"verifier scenario file escapes suite root: {verifier_file}"
            ) from exc
        payload = _read_json_file(resolved, label="verifier scenario")
        raw_id = payload.get("id")
        if raw_id is None:
            raw_id = payload.get("task_id")
        task_id = str(raw_id or "").strip()
        if not task_id:
            raise BenchError(f"verifier scenario missing id: {verifier_file}")
        raw_private = payload.get("private")
        private_by_id[task_id] = (
            copy.deepcopy(dict(raw_private)) if isinstance(raw_private, Mapping) else {}
        )
    return private_by_id


def _load_published_tools(env_root: Path) -> tuple[dict[str, Any], ...]:
    for candidate in (env_root / TOOLS, env_root / "world" / "tools_schema.json"):
        if not candidate.is_file() or candidate.is_symlink():
            continue
        try:
            raw = json.loads(candidate.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            raise BenchError(f"invalid tool schema file {candidate}: {exc}") from exc
        if not isinstance(raw, list):
            raise BenchError(f"tool schema file {candidate} must contain a JSON list")
        return tuple(
            _tool_spec_to_openai(item) for item in raw if isinstance(item, Mapping)
        )
    return ()


def _parse_tool_calls(raw_calls: Any) -> tuple[ToolCall, ...]:
    if not isinstance(raw_calls, Sequence) or isinstance(raw_calls, (str, bytes)):
        return ()
    parsed: list[ToolCall] = []
    for item in raw_calls:
        if isinstance(item, ToolCall):
            parsed.append(item)
        elif isinstance(item, Mapping):
            name = str(item.get("name") or "")
            raw_args = item.get("arguments")
            arguments = dict(raw_args) if isinstance(raw_args, Mapping) else {}
            error = item.get("error")
            parsed.append(
                ToolCall(
                    name=name,
                    arguments=arguments,
                    result=item.get("result"),
                    error=None if error is None else str(error),
                )
            )
    return tuple(parsed)


def _parse_messages(raw_messages: Any) -> tuple[dict[str, str], ...]:
    if not isinstance(raw_messages, Sequence) or isinstance(raw_messages, (str, bytes)):
        return ()
    parsed: list[dict[str, str]] = []
    for item in raw_messages:
        if isinstance(item, Mapping):
            parsed.append({str(k): str(v) for k, v in item.items()})
    return tuple(parsed)


class PackageEpisode:
    """Single-task episode backed by isolated ``WorldChild`` and ``VerifierChild`` lifecycles."""

    def __init__(
        self,
        runner: PackageTaskRunner,
        task_spec: BenchmarkTaskSpec,
        agent_task: Task,
        *,
        seed: int = 0,
    ) -> None:
        self._runner = runner
        self.task = task_spec
        self._agent_task = strip_task_private(agent_task)
        self._seed = seed
        self._host = runner._new_host()
        self._world: WorldChild | None = None
        self._active_tools: tuple[dict[str, Any], ...] = ()
        self._calls: list[ToolCall] = []
        self._messages: list[dict[str, str]] = []
        self._turns_used: int = 0
        self._max_turns: int | None = (
            runner._explicit_max_turns
            if runner._explicit_max_turns is not None
            else self._agent_task.max_turns
        )
        self._frozen: bool = False
        self._closed: bool = False
        self._final_state: Any = None
        self._state_collected: bool = False
        self._world_errored: bool = False
        self._world_timed_out: bool = False
        self._world_error_reason: str | None = None
        self._cached_verdict: dict[str, Any] | None = None

        try:
            self._world = self._host.open_world()
            active_specs = self._world.reset(self._agent_task, seed=self._seed)
            self._active_tools = tuple(
                _tool_spec_to_openai(spec) for spec in active_specs
            )
            self._runner._task_tools_cache[self._agent_task.id] = self._active_tools
        except BaseException:
            self.close()
            raise

    def get_prompt(self) -> str:
        return self._agent_task.prompt

    def list_tools(self) -> list[dict[str, Any]]:
        return [copy.deepcopy(tool) for tool in self._active_tools]

    def call_tool(
        self,
        name: str,
        arguments: Mapping[str, Any] | None = None,
    ) -> EpisodeStepResult:
        if self._frozen or self._closed:
            return EpisodeStepResult(
                output="Error: episode is already frozen",
                reward=0.0,
                finished=True,
                error=True,
            )
        if self._world_errored or self._world is None or not self._world.is_alive:
            return EpisodeStepResult(
                output=f"Error: {self._world_error_reason or 'world child is not running'}",
                reward=0.0,
                finished=True,
                error=True,
            )
        if self._max_turns is not None and self._turns_used >= self._max_turns:
            return EpisodeStepResult(
                output=f"Error: exceeded max_turns ({self._max_turns})",
                reward=0.0,
                finished=True,
                error=True,
            )

        args = copy.deepcopy(dict(arguments or {}))
        self._turns_used += 1
        self._runner._turns_used = self._turns_used
        try:
            result = self._world.call_tool(name, args)
        except ToolInvocationError as exc:
            self._calls.append(
                ToolCall(name=name, arguments=args, result=None, error=str(exc))
            )
            return EpisodeStepResult(
                output=f"Error: {exc}",
                reward=0.0,
                finished=False,
                error=True,
                metadata={"code": exc.code},
            )
        except ChildTimeoutError as exc:
            self._world_errored = True
            self._world_timed_out = True
            self._world_error_reason = f"world tool call timed out: {exc}"
            self._calls.append(
                ToolCall(name=name, arguments=args, result=None, error=str(exc))
            )
            self._stop_world()
            return EpisodeStepResult(
                output=f"Error: {exc}",
                reward=0.0,
                finished=True,
                error=True,
            )
        except PackageHostError as exc:
            self._world_errored = True
            self._world_error_reason = f"world child failed: {exc}"
            self._calls.append(
                ToolCall(name=name, arguments=args, result=None, error=str(exc))
            )
            self._stop_world()
            return EpisodeStepResult(
                output=f"Error: {exc}",
                reward=0.0,
                finished=True,
                error=True,
            )

        self._calls.append(
            ToolCall(name=name, arguments=args, result=result, error=None)
        )
        text = (
            result
            if isinstance(result, str)
            else json.dumps(result, sort_keys=True, ensure_ascii=False)
        )
        return EpisodeStepResult(
            output=text,
            reward=0.0,
            finished=False,
            error=False,
        )

    def _stop_world(self) -> None:
        if self._world is not None:
            world = self._world
            self._world = None
            world.close()

    def finalize(self) -> dict[str, Any]:
        """Freeze the episode, capture final world state, and terminate the world child."""
        self._frozen = True
        if not self._state_collected:
            try:
                if (
                    not self._world_errored
                    and self._world is not None
                    and self._world.is_alive
                ):
                    try:
                        self._final_state = self._world.state()
                    except ChildTimeoutError as exc:
                        self._world_errored = True
                        self._world_timed_out = True
                        self._world_error_reason = f"world.state() timed out: {exc}"
                    except (PackageChildError, PackageHostError) as exc:
                        self._world_errored = True
                        self._world_error_reason = f"world.state() failed: {exc}"
                self._state_collected = True
            finally:
                # Guarantee the world child is dead before any verifier child can start.
                self._stop_world()

        return {
            "task_id": self._agent_task.id,
            "state": copy.deepcopy(self._final_state),
            "calls": list(self._calls),
            "messages": copy.deepcopy(self._messages),
            "turns_used": self._turns_used,
            "max_turns": self._max_turns,
            "world_errored": self._world_errored,
            "world_timed_out": self._world_timed_out,
            "world_error_reason": self._world_error_reason,
        }

    def grade(self) -> dict[str, Any]:
        if self._cached_verdict is not None:
            return copy.deepcopy(self._cached_verdict)
        artifacts = self.finalize()
        verdict = self._runner.grade_trial(
            artifacts,
            task_id=self._agent_task.id,
            _host=self._host,
        )
        self._cached_verdict = copy.deepcopy(verdict)
        return verdict

    def close(self) -> None:
        if self._closed:
            return
        self._frozen = True
        self._closed = True
        try:
            self._stop_world()
            self._host.close()
        finally:
            self._runner._open_episodes.discard(self)


class PackageTaskRunner:
    """``BenchmarkRunnerProtocol`` implementation hosting sealed ``python_wheel`` packages."""

    runner_kind: str = RUNNER_KIND_ENV_PACKAGE
    world_runtime: str = WORLD_RUNTIME_ENV_PACKAGE

    def __init__(
        self,
        *,
        payload: PackagePayload,
        benchmark_id: str,
        domain: str,
        upstream_revision: str,
        package_digest: str,
        default_tools: Sequence[Mapping[str, Any]],
        agent_tasks: Mapping[str, Task],
        verifier_private: Mapping[str, Mapping[str, Any]],
        verifier_loaded: bool,
        max_turns: int | None = None,
        explicit_max_turns: int | None = None,
        source_mode: str = SOURCE_MODE_SEALED_RELEASE,
        verification_mode: str = VERIFICATION_MODE_ENV_PACKAGE,
        hosted: bool | None = None,
        environ: Mapping[str, str] | None = None,
        _temp_dir: tempfile.TemporaryDirectory[str] | None = None,
    ) -> None:
        self._payload = payload
        self._manifest = payload.manifest
        self.benchmark_id = str(benchmark_id)
        self.domain = str(domain)
        self.upstream_revision = str(upstream_revision)
        self.grader_kind = GRADER_KIND_ENV_PACKAGE
        self.verification_mode = str(verification_mode)
        self.source_mode = str(source_mode)
        self.source_digest = str(package_digest)
        self.fixture_digest = str(package_digest)
        self.unserved_tasks: dict[str, str] = {}

        self._explicit_max_turns = explicit_max_turns
        self._max_turns = (
            int(max_turns)
            if max_turns is not None
            else int(self._manifest.limits.max_turns)
        )
        self._hosted = hosted
        self._environ = None if environ is None else dict(environ)
        self._temp_dir = _temp_dir

        self._default_tools: tuple[dict[str, Any], ...] = tuple(
            _tool_spec_to_openai(tool) for tool in default_tools
        )
        self._agent_tasks: dict[str, Task] = {
            task_id: strip_task_private(task) for task_id, task in agent_tasks.items()
        }
        self._verifier_private: dict[str, dict[str, Any]] = {
            task_id: copy.deepcopy(dict(private_payload))
            for task_id, private_payload in verifier_private.items()
        }
        self._verifier_loaded = bool(verifier_loaded)
        self._task_tools_cache: dict[str, tuple[dict[str, Any], ...]] = {}
        self._open_episodes: set[PackageEpisode] = set()
        self._turns_used: int = 0

    def _new_host(self) -> PackageHost:
        return PackageHost(
            self._payload,
            hosted=self._hosted,
            environ=self._environ,
            verify_timeout=DEFAULT_VERIFY_TIMEOUT_SECONDS,
        )

    @property
    def turns_used(self) -> int:
        return self._turns_used

    @property
    def max_turns(self) -> int | None:
        return self._max_turns

    @classmethod
    def from_sealed_release(
        cls,
        env_archive: str | Path,
        *,
        suite_archive: str | Path | None = None,
        suite_path: str | Path | None = None,
        expected_env_digest: str | None = None,
        max_turns: int | None = None,
        load_verifier: bool = True,
    ) -> PackageTaskRunner:
        """Boot a ``PackageTaskRunner`` strictly from sealed release archive(s) or directory."""
        env_root, suite_root, temp_dir = _resolve_unpacked_release_dirs(
            env_archive,
            suite_archive=suite_archive if load_verifier else None,
            suite_path=suite_path if load_verifier else None,
            expected_env_digest=expected_env_digest,
            unpack_suite=load_verifier,
            auto_discover_suite=load_verifier,
        )
        try:
            env_manifest = _verify_env_package_integrity(env_root)
            world_config = _read_json_file(
                env_root / "world" / "world_config.json",
                label="world/world_config.json",
            )
            if world_config.get("world_runtime") != WORLD_RUNTIME_ENV_PACKAGE:
                raise BenchError(
                    f"expected world_runtime={WORLD_RUNTIME_ENV_PACKAGE!r}, "
                    f"got {world_config.get('world_runtime')!r}"
                )

            suite_manifest: dict[str, Any] | None = None
            if suite_root is not None:
                suite_manifest = _verify_release_manifest(
                    suite_root,
                    SUITE_MANIFEST,
                    check_world_executables=False,
                )
                if env_manifest is not None and suite_manifest is not None:
                    env_digest = env_manifest.get("digest")
                    suite_env = suite_manifest.get("environment")
                    suite_env_digest = (
                        suite_env.get("digest")
                        if isinstance(suite_env, Mapping)
                        else None
                    )
                    if (
                        isinstance(env_digest, str)
                        and isinstance(suite_env_digest, str)
                        and env_digest != suite_env_digest
                    ):
                        raise BenchError(
                            f"suite environment digest {suite_env_digest} does not match "
                            f"sealed environment digest {env_digest}"
                        )

            world_files = _read_package_tree(
                env_root / "world" / "package",
                label="world/package",
            )
            manifest_bytes = world_files.get(MANIFEST_FILENAME)
            if manifest_bytes is None:
                raise BenchError(
                    f"sealed world/package is missing required {MANIFEST_FILENAME}"
                )
            try:
                manifest = load_manifest_toml(manifest_bytes.decode("utf-8"))
            except (UnicodeDecodeError, ManifestError, ValidationError) as exc:
                raise BenchError(f"invalid {MANIFEST_FILENAME} in sealed release: {exc}") from exc

            if manifest.kind is not PackageKind.PYTHON_WHEEL:
                raise BenchError(
                    f"PackageTaskRunner only supports python_wheel packages, got {manifest.kind.value!r}"
                )

            config_name = world_config.get("package_name")
            if isinstance(config_name, str) and config_name and config_name != manifest.name:
                raise BenchError(
                    f"world_config package_name {config_name!r} disagrees with manifest {manifest.name!r}"
                )
            config_version = world_config.get("package_version")
            if (
                isinstance(config_version, str)
                and config_version
                and config_version != manifest.version
            ):
                raise BenchError(
                    f"world_config package_version {config_version!r} disagrees with manifest {manifest.version!r}"
                )

            verifier_files: dict[str, bytes] = {}
            verifier_loaded = False
            if load_verifier and suite_root is not None:
                verifier_pkg_dir = suite_root / "verifier" / "package"
                if verifier_pkg_dir.exists():
                    verifier_files = _read_package_tree(
                        verifier_pkg_dir,
                        label="verifier/package",
                    )
                    verifier_manifest_bytes = verifier_files.get(MANIFEST_FILENAME)
                    if verifier_manifest_bytes is None:
                        raise BenchError(
                            f"sealed verifier/package is missing required {MANIFEST_FILENAME}"
                        )
                    try:
                        verifier_manifest = load_manifest_toml(
                            verifier_manifest_bytes.decode("utf-8")
                        )
                    except (UnicodeDecodeError, ManifestError, ValidationError) as exc:
                        raise BenchError(
                            f"invalid {MANIFEST_FILENAME} in verifier/package: {exc}"
                        ) from exc
                    if verifier_manifest.model_dump(
                        mode="json", by_alias=True
                    ) != manifest.model_dump(mode="json", by_alias=True):
                        raise BenchError(
                            "verifier/package manifest disagrees with world/package manifest"
                        )
                    verifier_loaded = True

            try:
                payload = PackagePayload(
                    manifest=manifest,
                    world_files=world_files,
                    verifier_files=verifier_files,
                )
            except (PackageHostError, PackageSizeError) as exc:
                raise BenchError(f"invalid sealed package payload: {exc}") from exc

            default_tools = _load_published_tools(env_root)
            limits = world_config.get("limits")
            config_max_turns = (
                limits.get("max_turns")
                if isinstance(limits, Mapping)
                and isinstance(limits.get("max_turns"), int)
                and not isinstance(limits.get("max_turns"), bool)
                else manifest.limits.max_turns
            )
            resolved_max_turns = max_turns if max_turns is not None else config_max_turns

            agent_tasks = _load_scenarios_from_dir(
                env_root,
                default_max_turns=resolved_max_turns,
            )
            if suite_root is not None:
                suite_tasks = _load_scenarios_from_dir(
                    suite_root,
                    default_max_turns=resolved_max_turns,
                    suite_manifest=suite_manifest,
                )
                for task_id, task in suite_tasks.items():
                    agent_tasks.setdefault(task_id, task)

            verifier_private = (
                _load_verifier_private(suite_root)
                if load_verifier and suite_root is not None
                else {}
            )

            raw_benchmark_id = (
                world_config.get("benchmark_id")
                or (env_manifest.get("name") if env_manifest is not None else None)
                or _slug_from_package_name(manifest.name)
            )
            package_digest = str(
                world_config.get("package_digest")
                or (env_manifest.get("digest") if env_manifest is not None else "")
                or ""
            )
            upstream_revision = str(
                world_config.get("upstream_revision")
                or manifest.version
                or "sealed"
            )

            return cls(
                payload=payload,
                benchmark_id=str(raw_benchmark_id),
                domain=manifest.domain.value,
                upstream_revision=upstream_revision,
                package_digest=package_digest,
                default_tools=default_tools,
                agent_tasks=agent_tasks,
                verifier_private=verifier_private,
                verifier_loaded=verifier_loaded,
                max_turns=resolved_max_turns,
                explicit_max_turns=max_turns,
                _temp_dir=temp_dir,
            )
        except Exception:
            if temp_dir is not None:
                temp_dir.cleanup()
            raise

    def list_splits(self) -> list[str]:
        splits = sorted({task.split for task in self._agent_tasks.values()})
        return splits or ["test"]

    def available_task_ids(self) -> tuple[str, ...]:
        return tuple(self._agent_tasks.keys())

    def _task_spec_for(self, task: Task) -> BenchmarkTaskSpec:
        return BenchmarkTaskSpec(
            task_id=task.id,
            benchmark_id=self.benchmark_id,
            split=task.split,
            prompt=task.prompt,
            domain=self.domain,
            tools=tuple(copy.deepcopy(tool) for tool in self._default_tools),
            metadata={
                "max_turns": task.max_turns,
                "package_name": self._manifest.name,
                "package_version": self._manifest.version,
            },
            known_failure=False,
        )

    def _resolve_agent_task(self, task: BenchmarkTaskSpec | str) -> Task:
        task_id = task.task_id if isinstance(task, BenchmarkTaskSpec) else str(task)
        found = self._agent_tasks.get(task_id)
        if found is None:
            raise BenchError(f"unknown task_id {task_id!r} for {self.benchmark_id!r}")
        return found

    def list_tasks(self, split: str | None = "test") -> list[BenchmarkTaskSpec]:
        out: list[BenchmarkTaskSpec] = []
        for task in self._agent_tasks.values():
            if split is not None and task.split != split:
                continue
            out.append(self._task_spec_for(task))
        return out

    def list_tools(
        self,
        task: BenchmarkTaskSpec | str | None = None,
    ) -> list[dict[str, Any]]:
        if task is None:
            if not self._default_tools:
                with self._new_host() as host, host.open_world() as world:
                    self._default_tools = tuple(
                        _tool_spec_to_openai(spec) for spec in world.tools
                    )
            return [copy.deepcopy(tool) for tool in self._default_tools]

        agent_task = self._resolve_agent_task(task)
        cached = self._task_tools_cache.get(agent_task.id)
        if cached is not None:
            return [copy.deepcopy(tool) for tool in cached]

        with self._new_host() as host, host.open_world() as world:
            active_specs = world.list_tools(agent_task)
        converted = tuple(_tool_spec_to_openai(spec) for spec in active_specs)
        self._task_tools_cache[agent_task.id] = converted
        return [copy.deepcopy(tool) for tool in converted]

    def open_episode(self, task: BenchmarkTaskSpec | str) -> PackageEpisode:
        agent_task = self._resolve_agent_task(task)
        spec = self._task_spec_for(agent_task)
        episode = PackageEpisode(self, spec, agent_task)
        self._open_episodes.add(episode)
        return episode

    def _build_verdict_from_outcome(
        self,
        *,
        task_id: str,
        outcome: VerificationOutcome,
        turns_used: int,
        max_turns: int | None,
        call_count: int,
    ) -> dict[str, Any]:
        evidence = outcome.evidence
        episode_observation: dict[str, Any] = {
            "world_state": dict(evidence.world_state) if evidence is not None else {},
            "turns_used": int(turns_used),
            "tool_calls": int(call_count),
        }
        raw_verifier_observation: dict[str, Any] = {
            "grading_status": outcome.grading_status.value,
            "passed": outcome.passed,
            "reason": outcome.reason,
            "timed_out": outcome.timed_out,
            "errored": outcome.errored,
        }
        components_observation: dict[str, float] = (
            dict(evidence.components) if evidence is not None else {}
        )
        notes: tuple[str, ...] = (outcome.reason,) if outcome.reason else ()
        observation = WorldObservation(
            world_runtime=self.world_runtime,
            grader_kind=self.grader_kind,
            raw_verifier=raw_verifier_observation,
            episode=episode_observation,
            components=components_observation,
            notes=notes,
        )

        is_graded = (
            outcome.grading_status is GradingStatus.GRADED
            and isinstance(outcome.passed, bool)
        )
        verdict = build_trusted_verdict(
            grader_kind=self.grader_kind,
            benchmark_id=self.benchmark_id,
            upstream_revision=self.upstream_revision,
            task_id=task_id,
            passed=bool(outcome.passed) if is_graded else False,
            timed_out=outcome.timed_out,
            errored=outcome.errored,
            grading_status=(
                GradingStatus.GRADED.value
                if is_graded
                else GradingStatus.UNGRADED.value
            ),
            world_runtime=self.world_runtime,
            verification_mode=self.verification_mode,
            reason=outcome.reason,
            turns_used=turns_used,
            max_turns=max_turns,
            details={
                "grading_status": (
                    GradingStatus.GRADED.value
                    if is_graded
                    else GradingStatus.UNGRADED.value
                ),
                "tool_calls": int(call_count),
            },
            world_state=observation.to_dict(),
        )
        if not is_graded:
            verdict["reward"] = None
        return verdict

    def grade_trial(
        self,
        raw_artifacts: Mapping[str, Any],
        verifier_spec: Mapping[str, Any] | None = None,
        *,
        task_id: str | None = None,
        _host: PackageHost | None = None,
    ) -> dict[str, Any]:
        resolved_task_id = task_id or (
            str(raw_artifacts.get("task_id") or "")
            if isinstance(raw_artifacts, Mapping)
            else ""
        )
        if not resolved_task_id:
            raise BenchError("grade_trial requires task_id in raw_artifacts or task_id kwarg")

        agent_task = self._resolve_agent_task(resolved_task_id)
        raw_turns = (
            raw_artifacts.get("turns_used")
            if isinstance(raw_artifacts, Mapping)
            else None
        )
        turns_used = (
            int(raw_turns)
            if isinstance(raw_turns, int) and not isinstance(raw_turns, bool)
            else self._turns_used
        )
        raw_max_turns = (
            raw_artifacts.get("max_turns")
            if isinstance(raw_artifacts, Mapping)
            else None
        )
        effective_max_turns = (
            int(raw_max_turns)
            if isinstance(raw_max_turns, int) and not isinstance(raw_max_turns, bool)
            else self._max_turns
        )
        calls = _parse_tool_calls(
            raw_artifacts.get("calls") if isinstance(raw_artifacts, Mapping) else ()
        )
        messages = _parse_messages(
            raw_artifacts.get("messages") if isinstance(raw_artifacts, Mapping) else ()
        )

        if isinstance(raw_artifacts, Mapping) and raw_artifacts.get("world_errored"):
            outcome = VerificationOutcome(
                grading_status=GradingStatus.UNGRADED,
                passed=None,
                reward=None,
                evidence=None,
                reason=str(
                    raw_artifacts.get("world_error_reason")
                    or "world child failed before grading"
                ),
                timed_out=bool(raw_artifacts.get("world_timed_out", False)),
                errored=True,
            )
            return self._build_verdict_from_outcome(
                task_id=agent_task.id,
                outcome=outcome,
                turns_used=turns_used,
                max_turns=effective_max_turns,
                call_count=len(calls),
            )

        if not self._verifier_loaded:
            outcome = VerificationOutcome(
                grading_status=GradingStatus.UNGRADED,
                passed=None,
                reward=None,
                evidence=None,
                reason="verifier package is not loaded for this sealed release",
                timed_out=False,
                errored=False,
            )
            return self._build_verdict_from_outcome(
                task_id=agent_task.id,
                outcome=outcome,
                turns_used=turns_used,
                max_turns=effective_max_turns,
                call_count=len(calls),
            )

        if verifier_spec is not None and isinstance(verifier_spec.get("private"), Mapping):
            private_data = copy.deepcopy(dict(verifier_spec["private"]))
        else:
            private_data = copy.deepcopy(self._verifier_private.get(agent_task.id, {}))

        full_task = Task(
            id=agent_task.id,
            split=agent_task.split,
            prompt=agent_task.prompt,
            data=copy.deepcopy(dict(agent_task.data)),
            private=private_data,
            max_turns=agent_task.max_turns,
        )
        final_state = (
            raw_artifacts.get("state")
            if isinstance(raw_artifacts, Mapping)
            else None
        )
        finished_run = FinishedRun(
            task=full_task,
            state=final_state,
            calls=calls,
            messages=messages,
        )

        owns_host = _host is None
        active_host = self._new_host() if owns_host else _host
        try:
            outcome = active_host.verify_episode(finished_run)
        except (IsolationError, LifecycleError, PackageSizeError):
            raise
        except PackageHostError as exc:
            outcome = VerificationOutcome(
                grading_status=GradingStatus.UNGRADED,
                passed=None,
                reward=None,
                evidence=None,
                reason=f"verifier host error: {exc}",
                timed_out=isinstance(exc, ChildTimeoutError),
                errored=True,
            )
        finally:
            if owns_host:
                active_host.close()

        return self._build_verdict_from_outcome(
            task_id=agent_task.id,
            outcome=outcome,
            turns_used=turns_used,
            max_turns=effective_max_turns,
            call_count=len(calls),
        )

    def build_sealed_world_files(
        self,
        *,
        selected_task_ids: Sequence[str] | None = None,
        upstream_revision: str | None = None,
    ) -> tuple[dict[str, bytes], dict[str, bytes]]:
        task_ids = (
            list(selected_task_ids)
            if selected_task_ids is not None
            else list(self._agent_tasks.keys())
        )
        if not task_ids:
            raise BenchError("cannot seal env_package bundle with zero tasks")
        for task_id in task_ids:
            if task_id not in self._agent_tasks:
                raise BenchError(
                    f"selected task_id {task_id!r} not found in {self.benchmark_id!r}"
                )

        assert self._manifest.entrypoints is not None
        world_entrypoints: dict[str, Any] = {
            "world": self._manifest.entrypoints.world,
            "tools": list(self._manifest.entrypoints.tools),
        }
        if self._manifest.entrypoints.events is not None:
            world_entrypoints["events"] = self._manifest.entrypoints.events
        if self._manifest.entrypoints.persona is not None:
            world_entrypoints["persona"] = self._manifest.entrypoints.persona

        world_config = {
            "benchmark_id": self.benchmark_id,
            "entrypoints": world_entrypoints,
            "limits": self._manifest.limits.model_dump(mode="json"),
            "package_digest": self.source_digest,
            "package_name": self._manifest.name,
            "package_version": self._manifest.version,
            "upstream_revision": upstream_revision or self.upstream_revision,
            "world_runtime": self.world_runtime,
        }

        env_files: dict[str, bytes] = {
            "world/world_config.json": (
                json.dumps(world_config, indent=2, sort_keys=True, ensure_ascii=False)
                + "\n"
            ).encode("utf-8"),
            "world/tools_schema.json": (
                json.dumps(self.list_tools(), indent=2, sort_keys=True, ensure_ascii=False)
                + "\n"
            ).encode("utf-8"),
        }
        for rel_path, content in sorted(self._payload.world_files.items()):
            env_files[f"world/package/{rel_path}"] = content
        _attach_world_checksums(env_files)

        suite_files: dict[str, bytes] = {}
        for rel_path, content in sorted(self._payload.verifier_files.items()):
            suite_files[f"verifier/package/{rel_path}"] = content

        scenario_index: dict[str, str] = {}
        verifier_index: dict[str, str] = {}
        splits_map: dict[str, str] = {}
        for task_id in task_ids:
            task = self._agent_tasks[task_id]
            slug = safe_task_slug(task_id)
            scenario_rel = f"scenarios/{slug}/scenario.json"
            scenario_index[task_id] = scenario_rel
            scenario_bytes = (
                json.dumps(
                    {
                        "id": task.id,
                        "task_id": task.id,
                        "split": task.split,
                        "prompt": task.prompt,
                        "data": dict(task.data),
                        "max_turns": task.max_turns,
                    },
                    indent=2,
                    sort_keys=True,
                    ensure_ascii=False,
                )
                + "\n"
            ).encode("utf-8")
            env_files[scenario_rel] = scenario_bytes
            suite_files[scenario_rel] = scenario_bytes
            splits_map[task_id] = TRAIN if task.split == TRAIN else TEST

            if task_id in self._verifier_private:
                verifier_rel = f"verifier/scenarios/{slug}.json"
                verifier_index[task_id] = verifier_rel
                suite_files[verifier_rel] = (
                    json.dumps(
                        {
                            "id": task_id,
                            "task_id": task_id,
                            "split": task.split,
                            "private": self._verifier_private[task_id],
                        },
                        indent=2,
                        sort_keys=True,
                        ensure_ascii=False,
                    )
                    + "\n"
                ).encode("utf-8")

        env_files["scenarios/index.json"] = (
            json.dumps(scenario_index, indent=2, sort_keys=True) + "\n"
        ).encode("utf-8")
        suite_files["verifier/index.json"] = (
            json.dumps(verifier_index, indent=2, sort_keys=True) + "\n"
        ).encode("utf-8")
        suite_files["splits.json"] = dump_splits(splits_map)
        return env_files, suite_files

    def run_reference_parity(
        self,
        *,
        runtime_config: Mapping[str, Any] | None = None,
        upstream_runtime_config: Mapping[str, Any] | None = None,
        sample_size: int | None = None,
    ) -> dict[str, Any]:
        _ = runtime_config, upstream_runtime_config
        if not self._verifier_loaded or (
            self._manifest.entrypoints is None
            or self._manifest.entrypoints.reference is None
        ):
            raise BenchError(
                "run_reference_parity requires a loaded verifier package with a Reference entrypoint"
            )
        task_ids = list(self._agent_tasks.keys())
        if sample_size is not None:
            task_ids = task_ids[: max(1, int(sample_size))]

        rows: list[dict[str, Any]] = []
        matched = 0
        nop_failed_all = True
        with self._new_host() as host:
            for task_id in task_ids:
                agent_task = self._agent_tasks[task_id]
                full_task = Task(
                    id=agent_task.id,
                    split=agent_task.split,
                    prompt=agent_task.prompt,
                    data=copy.deepcopy(dict(agent_task.data)),
                    private=copy.deepcopy(self._verifier_private.get(task_id, {})),
                    max_turns=agent_task.max_turns,
                )
                nop_result = host.run_nop_episode(full_task)
                reference_result = host.run_reference_episode(full_task)
                nop_ok = (
                    nop_result.outcome.grading_status is GradingStatus.GRADED
                    and nop_result.outcome.passed is False
                )
                reference_ok = (
                    reference_result.reference_error is None
                    and reference_result.outcome.grading_status is GradingStatus.GRADED
                    and reference_result.outcome.passed is True
                )
                if not nop_ok:
                    nop_failed_all = False
                task_ok = nop_ok and reference_ok
                if task_ok:
                    matched += 1
                rows.append(
                    {
                        "task": task_id,
                        "upstream": "pass",
                        "hosted": "pass" if reference_ok else "fail",
                        "nop_passed": nop_result.outcome.passed,
                        "match": task_ok,
                        "known_failure": False,
                    }
                )

        all_ok = bool(rows) and matched == len(rows) and nop_failed_all
        return {
            "benchmark_id": self.benchmark_id,
            "runner_kind": self.runner_kind,
            "world_runtime": self.world_runtime,
            "rows": rows,
            "matched": matched,
            "total": len(rows),
            "is_matched": all_ok,
            "passed": all_ok,
            "known_failure_matched": nop_failed_all and bool(rows),
        }

    def close(self) -> None:
        for episode in list(self._open_episodes):
            episode.close()
        self._open_episodes.clear()
        if self._temp_dir is not None:
            self._temp_dir.cleanup()
            self._temp_dir = None


register_benchmark_runner(
    RUNNER_KIND_ENV_PACKAGE,
    world_runtime=WORLD_RUNTIME_ENV_PACKAGE,
    runner_cls=PackageTaskRunner,
)
