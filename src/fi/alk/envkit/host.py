"""Host side of the isolated envkit package children (`World`, `Verifier`, `Reference`).

Spawns untrusted package code exclusively through ``handler_host._Child`` over strict JSON
lines (never pickle). Enforces:
- Two separate child lifecycles: the world child receives only non-withheld environment files
  and always sees an empty ``task.private``; the verifier child receives the full package and
  may start only after the world child process is dead.
- Hosted isolation: any ``ALK_HANDLER_ISOLATION`` other than ``namespace`` is refused.
- 64 MiB unpacked payload ceiling on both host and child.
- Verifier failure handling: raise, timeout, crash, ``None``, ``Evidence(passed=None)``,
  or malformed junk always maps to ``grading_status="ungraded"``, ``passed=None``, ``reward=None``.
"""

from __future__ import annotations

import base64
import functools
import json
import math
import os
import signal
import subprocess
import tempfile
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import Enum
from pathlib import Path, PurePosixPath
from types import MappingProxyType
from typing import Any, Final

from pydantic import ValidationError

from fi.alk.extensions import contracts as extension_contracts
from fi.alk.extensions.contracts import (
    Event,
    Evidence,
    FinishedRun,
    Task,
    ToolCall,
    ToolSpec,
)
from fi.alk.harness.releases import ToolDefinition
from fi.alk.harness.secrets import is_hosted_or_sandbox_process
from fi.alk.harness.terminal_verdict import Decision, Status, reward_for
from fi.alk.harness.world import handler_host
from fi.alk.harness.world_door import FAULT_MODES

from .files import select
from .manifest import EnvPackageManifest, PackageKind, load_manifest
from .package import (
    MAX_PYTHON_WHEEL_UNPACKED_BYTES,
    LoadedPackage,
    PackageSizeError,
    PackedPackage,
    read_package,
)

__all__ = [
    "DEFAULT_CALL_TIMEOUT_SECONDS",
    "DEFAULT_STARTUP_TIMEOUT_SECONDS",
    "DEFAULT_TMP_SIZE",
    "DEFAULT_VERIFY_TIMEOUT_SECONDS",
    "MAX_CHILD_SOURCE_BYTES",
    "MAX_UNPACKED_PACKAGE_BYTES",
    "ChildRole",
    "ChildTimeoutError",
    "EpisodeResult",
    "GradingStatus",
    "IsolationError",
    "IsolationMode",
    "LifecycleError",
    "PackageChildError",
    "PackageHost",
    "PackageHostError",
    "PackagePayload",
    "ReferenceChild",
    "ToolInvocationError",
    "VerificationOutcome",
    "VerifierChild",
    "WorldChild",
    "child_program_source",
    "contracts_module_source",
    "resolve_isolation_mode",
    "strip_task_private",
]

MAX_UNPACKED_PACKAGE_BYTES: Final[int] = MAX_PYTHON_WHEEL_UNPACKED_BYTES
MAX_CHILD_SOURCE_BYTES: Final[int] = 100 * 1024
DEFAULT_TMP_SIZE: Final[str] = "96m"
DEFAULT_STARTUP_TIMEOUT_SECONDS: Final[float] = 30.0
DEFAULT_CALL_TIMEOUT_SECONDS: Final[float] = 30.0
DEFAULT_VERIFY_TIMEOUT_SECONDS: Final[float] = 60.0

_CHILD_SCRIPT_PATH: Final[Path] = Path(__file__).with_name("child.py")
_FILE_CHUNK_BYTES: Final[int] = 512 * 1024
_GRACEFUL_CLOSE_TIMEOUT_SECONDS: Final[float] = 2.0
_SUPERVISOR_TERM_TIMEOUT_SECONDS: Final[float] = 5.0
_INIT_EXIT_TIMEOUT_SECONDS: Final[float] = 5.0
_INIT_POLL_INTERVAL_SECONDS: Final[float] = 0.02
_PROCESS_SWEEP_TIMEOUT_SECONDS: Final[float] = 1.0
_MAX_RECORDED_SANDBOX_VIOLATIONS: Final[int] = 32
_VALID_SPLITS: Final[frozenset[str]] = frozenset({"train", "validation", "test"})
_FAULT_MODE_SET: Final[frozenset[str]] = frozenset(FAULT_MODES)
_EVIDENCE_KEYS: Final[frozenset[str]] = frozenset(
    {"passed", "world_state", "components", "reason"}
)


class ChildRole(str, Enum):
    WORLD = "world"
    VERIFIER = "verifier"
    REFERENCE = "reference"


class IsolationMode(str, Enum):
    NAMESPACE = "namespace"
    PROCESS = "process"


class GradingStatus(str, Enum):
    GRADED = "graded"
    UNGRADED = "ungraded"


class PackageHostError(handler_host.HandlerHostError):
    """Infrastructure or protocol error raised by the envkit package host."""


class IsolationError(PackageHostError):
    """Raised when ``ALK_HANDLER_ISOLATION`` violates package isolation policy."""


class LifecycleError(PackageHostError):
    """Raised when child lifecycle ordering is violated (e.g. verifier before world dies)."""


class ChildTimeoutError(PackageHostError):
    """Raised when a child operation exceeds its timeout."""


class PackageChildError(PackageHostError):
    """Raised when untrusted package code reports an error inside a child."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "package_error",
        exception_type: str | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.exception_type = exception_type


class ToolInvocationError(PackageChildError):
    """Raised when invoking a tool inside the world child fails."""

    def __init__(
        self,
        message: str,
        *,
        tool_name: str,
        code: str = "tool_error",
        exception_type: str | None = None,
    ) -> None:
        super().__init__(message, code=code, exception_type=exception_type)
        self.tool_name = tool_name


def _validate_relative_path(raw_path: str) -> str:
    if not raw_path or any(ord(char) < 32 for char in raw_path):
        raise PackageHostError(f"Unsafe package file path: {raw_path!r}")
    if raw_path.startswith("/") or raw_path.endswith("/") or "\\" in raw_path:
        raise PackageHostError(f"Unsafe package file path: {raw_path!r}")
    parsed = PurePosixPath(raw_path)
    parts = parsed.parts
    if (
        parsed.is_absolute()
        or not parts
        or ".." in parts
        or parsed.as_posix() != raw_path
    ):
        raise PackageHostError(f"Unsafe package file path: {raw_path!r}")
    if parts[0] == "fi" or (parts[0] == "src" and len(parts) > 1 and parts[1] == "fi"):
        raise PackageHostError(
            f"Package file targets reserved 'fi' namespace: {raw_path!r}"
        )
    return raw_path


def _validate_file_map(
    files: Mapping[str, bytes],
    *,
    label: str,
    max_unpacked_bytes: int,
) -> Mapping[str, bytes]:
    if max_unpacked_bytes < 1 or max_unpacked_bytes > MAX_UNPACKED_PACKAGE_BYTES:
        raise PackageSizeError(
            f"max_unpacked_bytes ({max_unpacked_bytes}) must be between 1 and "
            f"{MAX_UNPACKED_PACKAGE_BYTES}"
        )
    validated: dict[str, bytes] = {}
    total_bytes = 0
    for rel_path, content in sorted(files.items()):
        _validate_relative_path(rel_path)
        if not isinstance(content, (bytes, bytearray)):
            raise PackageHostError(f"{label} entry {rel_path!r} must be bytes")
        raw = bytes(content)
        total_bytes += len(raw)
        if total_bytes > max_unpacked_bytes:
            raise PackageSizeError(
                f"{label} unpacked size ({total_bytes} bytes) exceeds limit "
                f"({max_unpacked_bytes} bytes)"
            )
        validated[rel_path] = raw
    return MappingProxyType(validated)


def _is_plain_json(value: Any) -> bool:
    stack = [value]
    while stack:
        current = stack.pop()
        kind = type(current)
        if kind in (type(None), bool, int, str):
            continue
        if kind is float:
            if not math.isfinite(current):
                return False
            continue
        if kind is list:
            stack.extend(current)
            continue
        if kind is dict:
            for key, item in current.items():
                if type(key) is not str:
                    return False
                stack.append(item)
            continue
        return False
    return True


def _ensure_plain_json(value: Any, *, label: str) -> Any:
    if not _is_plain_json(value):
        raise PackageHostError(f"{label} must be strictly plain JSON")
    try:
        json.dumps(value, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise PackageHostError(f"{label} is not JSON-serializable: {exc}") from exc
    return value


@functools.lru_cache(maxsize=1)
def child_program_source() -> str:
    """Return the source code of ``envkit/child.py`` after verifying the 100 KiB cap."""
    source = _CHILD_SCRIPT_PATH.read_text(encoding="utf-8")
    size = len(source.encode("utf-8"))
    if size >= MAX_CHILD_SOURCE_BYTES:
        raise PackageHostError(
            f"envkit/child.py is {size} bytes; must stay under {MAX_CHILD_SOURCE_BYTES} bytes"
        )
    return source


@functools.lru_cache(maxsize=1)
def contracts_module_source() -> str:
    """Return the authoritative source of ``fi.alk.extensions.contracts``."""
    contracts_file = extension_contracts.__file__
    if not contracts_file:
        raise PackageHostError("fi.alk.extensions.contracts has no source file")
    return Path(contracts_file).read_text(encoding="utf-8")


def resolve_isolation_mode(
    *,
    hosted: bool | None = None,
    environ: Mapping[str, str] | None = None,
) -> IsolationMode:
    """Resolve and validate ``ALK_HANDLER_ISOLATION`` for package execution.

    When hosted (explicitly via ``hosted=True`` or detected via
    ``is_hosted_or_sandbox_process``), any setting other than ``namespace`` (or unset,
    which selects ``namespace``) is refused. On non-hosted laptop runs, unset defaults
    to ``process``; ``in-process`` is always refused for packages.
    """
    source = os.environ if environ is None else environ
    # Fail closed if running inside a hosted sandbox worker regardless of hosted=False.
    is_hosted = bool(hosted) or is_hosted_or_sandbox_process(source)
    raw_mode = source.get("ALK_HANDLER_ISOLATION", "").strip()

    if is_hosted:
        if raw_mode in ("", IsolationMode.NAMESPACE.value):
            return IsolationMode.NAMESPACE
        raise IsolationError(
            f"Hosted package execution requires ALK_HANDLER_ISOLATION="
            f"{IsolationMode.NAMESPACE.value!r}, refusing {raw_mode!r}"
        )

    if not raw_mode:
        return IsolationMode.PROCESS
    if raw_mode == IsolationMode.NAMESPACE.value:
        return IsolationMode.NAMESPACE
    if raw_mode == IsolationMode.PROCESS.value:
        return IsolationMode.PROCESS
    if raw_mode == handler_host.IN_PROCESS:
        raise IsolationError(
            "Package code never runs in-process; set ALK_HANDLER_ISOLATION='namespace' "
            "or ALK_HANDLER_ISOLATION='process'"
        )
    raise IsolationError(
        f"Invalid ALK_HANDLER_ISOLATION={raw_mode!r}; expected "
        f"{IsolationMode.NAMESPACE.value!r} or {IsolationMode.PROCESS.value!r}"
    )


def strip_task_private(task: Task) -> Task:
    """Return a copy of ``task`` with ``private`` guaranteed empty for the world child."""
    return Task(
        id=task.id,
        split=task.split,
        prompt=task.prompt,
        data=dict(task.data),
        private={},
        max_turns=task.max_turns,
    )


def _encode_task(task: Task, *, include_private: bool) -> dict[str, Any]:
    effective = task if include_private else strip_task_private(task)
    payload: dict[str, Any] = {
        "id": effective.id,
        "split": effective.split,
        "prompt": effective.prompt,
        "data": _ensure_plain_json(dict(effective.data), label="task.data"),
        "private": (
            _ensure_plain_json(dict(effective.private), label="task.private")
            if include_private
            else {}
        ),
        "max_turns": effective.max_turns,
    }
    return payload


def _decode_task(raw: Any) -> Task:
    if not isinstance(raw, dict):
        raise PackageHostError("Child returned malformed task payload")
    split = raw.get("split")
    if split not in _VALID_SPLITS:
        raise PackageHostError(f"Child returned invalid task split: {split!r}")
    task_id = raw.get("id")
    prompt = raw.get("prompt")
    data = raw.get("data", {})
    private = raw.get("private", {})
    max_turns = raw.get("max_turns", 20)
    if not isinstance(task_id, str) or not task_id:
        raise PackageHostError("Child returned empty task.id")
    if not isinstance(prompt, str):
        raise PackageHostError("Child returned non-string task.prompt")
    if not isinstance(data, dict) or not _is_plain_json(data):
        raise PackageHostError("Child returned non-JSON task.data")
    if not isinstance(private, dict) or not _is_plain_json(private):
        raise PackageHostError("Child returned non-JSON task.private")
    if isinstance(max_turns, bool) or not isinstance(max_turns, int) or max_turns < 1:
        raise PackageHostError("Child returned invalid task.max_turns")
    return Task(
        id=task_id,
        split=split,
        prompt=prompt,
        data=dict(data),
        private=dict(private),
        max_turns=max_turns,
    )


def _encode_finished_run(run: FinishedRun) -> dict[str, Any]:
    encoded_calls: list[dict[str, Any]] = []
    for call in run.calls:
        encoded_calls.append(
            {
                "name": call.name,
                "arguments": _ensure_plain_json(
                    dict(call.arguments), label=f"call[{call.name}].arguments"
                ),
                "result": _ensure_plain_json(
                    call.result, label=f"call[{call.name}].result"
                ),
                "error": call.error,
            }
        )
    encoded_messages = [
        {str(key): str(val) for key, val in message.items()}
        for message in run.messages
    ]
    return {
        "task": _encode_task(run.task, include_private=True),
        "state": _ensure_plain_json(run.state, label="run.state"),
        "calls": encoded_calls,
        "messages": encoded_messages,
    }


def _validate_tool_specs(raw_tools: Any) -> tuple[ToolSpec, ...]:
    if not isinstance(raw_tools, list):
        raise PackageChildError(
            "World child returned malformed tool list", code="invalid_tools"
        )
    specs: list[ToolSpec] = []
    seen_names: set[str] = set()
    for item in raw_tools:
        if not isinstance(item, dict):
            raise PackageChildError(
                "World child returned non-object tool specification",
                code="invalid_tools",
            )
        try:
            spec = ToolSpec.model_validate(item)
            # Validate Draft 2020-12 JSON Schema using releases.ToolDefinition.
            ToolDefinition.model_validate(spec.model_dump(mode="json"))
        except ValidationError as exc:
            raise PackageChildError(
                f"Invalid tool specification returned by world child: {exc}",
                code="invalid_tools",
            ) from exc
        if spec.name in seen_names:
            raise PackageChildError(
                f"Duplicate tool name returned by world child: {spec.name!r}",
                code="invalid_tools",
            )
        seen_names.add(spec.name)
        specs.append(spec)
    return tuple(specs)


def _validate_events(raw_events: Any) -> tuple[Event, ...]:
    if not isinstance(raw_events, list):
        raise PackageChildError(
            "World child returned malformed events list", code="invalid_event"
        )
    events: list[Event] = []
    for item in raw_events:
        if not isinstance(item, dict):
            raise PackageChildError(
                "World child returned non-object event", code="invalid_event"
            )
        after_call = item.get("after_call")
        text = item.get("text", "")
        fault = item.get("fault")
        tool_name = item.get("tool")
        if isinstance(after_call, bool) or not isinstance(after_call, int) or after_call < 0:
            raise PackageChildError(
                f"Invalid Event.after_call: {after_call!r}", code="invalid_event"
            )
        if not isinstance(text, str):
            raise PackageChildError("Event.text must be a string", code="invalid_event")
        if fault is not None:
            if not isinstance(fault, str) or fault not in _FAULT_MODE_SET:
                raise PackageChildError(
                    f"Invalid Event.fault {fault!r}; expected one of {sorted(_FAULT_MODE_SET)}",
                    code="invalid_event",
                )
        if tool_name is not None and not isinstance(tool_name, str):
            raise PackageChildError(
                "Event.tool must be a string or None", code="invalid_event"
            )
        events.append(
            Event(after_call=after_call, text=text, fault=fault, tool=tool_name)
        )
    return tuple(events)


@dataclass(frozen=True)
class PackagePayload:
    """Validated file maps for both child roles, strictly capped at 64 MiB unpacked."""

    manifest: EnvPackageManifest
    world_files: Mapping[str, bytes]
    verifier_files: Mapping[str, bytes]
    max_unpacked_bytes: int = MAX_UNPACKED_PACKAGE_BYTES

    def __post_init__(self) -> None:
        if self.manifest.kind is not PackageKind.PYTHON_WHEEL:
            raise PackageHostError(
                f"PackageHost only executes python_wheel packages, got {self.manifest.kind.value!r}"
            )
        if self.manifest.entrypoints is None:
            raise PackageHostError("python_wheel manifest is missing [entrypoints]")
        validated_world = _validate_file_map(
            self.world_files,
            label="world package",
            max_unpacked_bytes=self.max_unpacked_bytes,
        )
        validated_verifier = _validate_file_map(
            self.verifier_files,
            label="verifier package",
            max_unpacked_bytes=self.max_unpacked_bytes,
        )
        object.__setattr__(self, "world_files", validated_world)
        object.__setattr__(self, "verifier_files", validated_verifier)

    @classmethod
    def from_directory(
        cls,
        root: str | Path,
        *,
        manifest: EnvPackageManifest | None = None,
        max_unpacked_bytes: int = MAX_UNPACKED_PACKAGE_BYTES,
    ) -> PackagePayload:
        root_path = Path(root).resolve()
        active_manifest = load_manifest(root_path) if manifest is None else manifest
        selection = select(root_path, active_manifest)
        world_files = {
            decision.path: decision.source_path.read_bytes()
            for decision in selection.environment_files
        }
        verifier_files = {
            decision.path: decision.source_path.read_bytes()
            for decision in selection.suite_files
        }
        return cls(
            manifest=active_manifest,
            world_files=world_files,
            verifier_files=verifier_files,
            max_unpacked_bytes=max_unpacked_bytes,
        )

    @classmethod
    def from_packed(
        cls,
        packed: PackedPackage,
        *,
        max_unpacked_bytes: int = MAX_UNPACKED_PACKAGE_BYTES,
    ) -> PackagePayload:
        world_files = {
            decision.path: decision.source_path.read_bytes()
            for decision in packed.selection.environment_files
        }
        verifier_files = {
            decision.path: decision.source_path.read_bytes()
            for decision in packed.selection.suite_files
        }
        return cls(
            manifest=packed.manifest,
            world_files=world_files,
            verifier_files=verifier_files,
            max_unpacked_bytes=max_unpacked_bytes,
        )

    @classmethod
    def from_loaded(
        cls,
        loaded: LoadedPackage,
        *,
        max_unpacked_bytes: int = MAX_UNPACKED_PACKAGE_BYTES,
    ) -> PackagePayload:
        # Delegate withheld filtering to `envkit.files.select` as the single source of truth.
        with tempfile.TemporaryDirectory(prefix="alk_envkit_select_") as tmpdir:
            temp_root = Path(tmpdir)
            for rel_path, content in loaded.files.items():
                _validate_relative_path(rel_path)
                target = temp_root / rel_path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(content)
            selection = select(temp_root, loaded.manifest)
            world_files = {
                decision.path: loaded.files[decision.path]
                for decision in selection.environment_files
            }
            verifier_files = {
                decision.path: loaded.files[decision.path]
                for decision in selection.suite_files
            }
        return cls(
            manifest=loaded.manifest,
            world_files=world_files,
            verifier_files=verifier_files,
            max_unpacked_bytes=max_unpacked_bytes,
        )

    @classmethod
    def from_archive(
        cls,
        archive_path: str | Path,
        *,
        expected_digest: str | None = None,
        max_unpacked_bytes: int = MAX_UNPACKED_PACKAGE_BYTES,
    ) -> PackagePayload:
        loaded = read_package(
            archive_path,
            expected_digest=expected_digest,
            max_unpacked_bytes=max_unpacked_bytes,
        )
        return cls.from_loaded(loaded, max_unpacked_bytes=max_unpacked_bytes)


@dataclass(frozen=True)
class VerificationOutcome:
    """Host-owned grading outcome derived from verifier evidence."""

    grading_status: GradingStatus
    passed: bool | None
    reward: float | None
    evidence: Evidence | None
    reason: str = ""
    timed_out: bool = False
    errored: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "grading_status": self.grading_status.value,
            "passed": self.passed,
            "reward": self.reward,
            "reason": self.reason,
            "timed_out": self.timed_out,
            "errored": self.errored,
            "world_state": (
                dict(self.evidence.world_state) if self.evidence is not None else {}
            ),
            "components": (
                dict(self.evidence.components) if self.evidence is not None else {}
            ),
        }


def _ungraded_outcome(
    reason: str,
    *,
    evidence: Evidence | None = None,
    timed_out: bool = False,
    errored: bool = True,
) -> VerificationOutcome:
    decision = Decision(
        status=Status.ERRORED,
        failure_code="verifier_ungraded",
        failure_detail=reason[:500],
    )
    return VerificationOutcome(
        grading_status=GradingStatus.UNGRADED,
        passed=None,
        reward=reward_for(decision),
        evidence=evidence,
        reason=reason[:2000],
        timed_out=timed_out,
        errored=errored,
    )


def _outcome_from_raw_evidence(raw_evidence: Any) -> VerificationOutcome:
    if not isinstance(raw_evidence, dict) or set(raw_evidence.keys()) != _EVIDENCE_KEYS:
        return _ungraded_outcome("verifier returned malformed evidence payload")

    passed = raw_evidence["passed"]
    if passed is not None and type(passed) is not bool:
        return _ungraded_outcome(
            f"verifier returned non-boolean Evidence.passed ({type(passed).__name__})"
        )

    world_state = raw_evidence["world_state"]
    if not isinstance(world_state, dict) or not _is_plain_json(world_state):
        return _ungraded_outcome("verifier returned invalid Evidence.world_state")

    raw_components = raw_evidence["components"]
    if not isinstance(raw_components, dict):
        return _ungraded_outcome("verifier returned invalid Evidence.components")
    components: dict[str, float] = {}
    for key, value in raw_components.items():
        if type(key) is not str:
            return _ungraded_outcome("verifier returned non-string component key")
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return _ungraded_outcome(
                f"verifier returned non-numeric component value for {key!r}"
            )
        numeric = float(value)
        if not math.isfinite(numeric) or numeric < 0.0 or numeric > 1.0:
            return _ungraded_outcome(
                f"verifier returned out-of-range component value for {key!r}"
            )
        components[key] = numeric

    reason = raw_evidence["reason"]
    if not isinstance(reason, str):
        return _ungraded_outcome("verifier returned non-string Evidence.reason")

    evidence = Evidence(
        passed=passed,
        world_state=MappingProxyType(dict(world_state)),
        components=MappingProxyType(components),
        reason=reason[:2000],
    )
    if passed is None:
        return _ungraded_outcome(
            reason or "verifier returned Evidence(passed=None)",
            evidence=evidence,
            timed_out=False,
            errored=False,
        )

    decision = Decision(status=Status.PASSED if passed else Status.FAILED)
    return VerificationOutcome(
        grading_status=GradingStatus.GRADED,
        passed=passed,
        reward=reward_for(decision),
        evidence=evidence,
        reason=reason[:2000],
        timed_out=False,
        errored=False,
    )


@dataclass(frozen=True)
class EpisodeResult:
    """Combined trace and host verification outcome for a completed episode."""

    run: FinishedRun
    outcome: VerificationOutcome
    tools: tuple[ToolSpec, ...]
    reference_error: str | None = None


@dataclass(frozen=True)
class _ProcStatEntry:
    pid: int
    state: str
    ppid: int
    pgid: int
    sid: int
    starttime: int


def _read_proc_stat_table() -> dict[int, _ProcStatEntry] | None:
    if not os.path.isdir("/proc"):
        return None
    try:
        names = os.listdir("/proc")
    except OSError:
        return None
    table: dict[int, _ProcStatEntry] = {}
    for entry in names:
        if not entry.isdigit():
            continue
        pid = int(entry)
        try:
            raw = Path(f"/proc/{entry}/stat").read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        rparen = raw.rfind(")")
        if rparen < 0:
            continue
        fields = raw[rparen + 2 :].split()
        if len(fields) < 20:
            continue
        try:
            table[pid] = _ProcStatEntry(
                pid=pid,
                state=fields[0],
                ppid=int(fields[1]),
                pgid=int(fields[2]),
                sid=int(fields[3]),
                starttime=int(fields[19]),
            )
        except ValueError:
            continue
    return table


def _is_root_alive_in_table(
    table: Mapping[int, _ProcStatEntry],
    root_pid: int,
) -> bool:
    entry = table.get(root_pid)
    return entry is not None and entry.state not in ("Z", "X")


def _find_lingering_entries(
    table: Mapping[int, _ProcStatEntry],
    *,
    root_pid: int,
    include_group: bool,
) -> list[_ProcStatEntry]:
    children_by_ppid: dict[int, list[int]] = {}
    for pid, entry in table.items():
        children_by_ppid.setdefault(entry.ppid, []).append(pid)

    matched: dict[int, _ProcStatEntry] = {}
    visited: set[int] = {root_pid}
    stack: list[int] = list(children_by_ppid.get(root_pid, ()))
    while stack:
        current = stack.pop()
        if current in visited:
            continue
        visited.add(current)
        entry = table.get(current)
        if entry is not None and entry.state not in ("Z", "X"):
            matched[current] = entry
        stack.extend(children_by_ppid.get(current, ()))

    if include_group:
        host_pid = os.getpid()
        host_pgid = os.getpgrp()
        host_sid = os.getsid(0) if hasattr(os, "getsid") else host_pgid
        check_pgid = root_pid != host_pgid
        check_sid = root_pid != host_sid
        for pid, entry in table.items():
            if pid == root_pid or pid == host_pid or entry.state in ("Z", "X"):
                continue
            if (check_pgid and entry.pgid == root_pid) or (
                check_sid and entry.sid == root_pid
            ):
                matched[pid] = entry

    return [matched[pid] for pid in sorted(matched)]


def _kill_entries_sigkill(entries: list[_ProcStatEntry]) -> None:
    host_pid = os.getpid()
    for entry in entries:
        if entry.pid <= 0 or entry.pid == host_pid:
            continue
        try:
            os.kill(entry.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass


def _kill_pid_group(pgid: int) -> None:
    if pgid <= 0 or pgid == os.getpid() or pgid == os.getpgrp():
        return
    try:
        os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    # Reap if reparented to this process (e.g. host running as subreaper/PID 1).
    try:
        os.waitpid(pid, os.WNOHANG)
    except ChildProcessError:
        pass
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _wait_pid_dead(pid: int, *, timeout: float) -> bool:
    if not _is_pid_alive(pid):
        return True
    deadline = time.monotonic() + max(0.0, timeout)
    while time.monotonic() < deadline:
        time.sleep(_INIT_POLL_INTERVAL_SECONDS)
        if not _is_pid_alive(pid):
            return True
    return not _is_pid_alive(pid)


class _ManagedChild:
    """Shared JSON-lines transport over ``handler_host._Child``."""

    def __init__(
        self,
        *,
        role: ChildRole,
        mode: IsolationMode,
        files: Mapping[str, bytes],
        entrypoints: Mapping[str, Any],
        max_unpacked_bytes: int,
        tmp_size: str,
        startup_timeout: float,
        default_timeout: float,
        on_close: Callable[[_ManagedChild], None] | None = None,
    ) -> None:
        self.role = role
        self.mode = mode
        self._default_timeout = default_timeout
        self._on_close = on_close
        self._started_at: float = time.monotonic()
        self._closed_at: float | None = None
        self._child: handler_host._Child | None = None
        self._process: subprocess.Popen[bytes] | None = None
        self._pid: int | None = None
        self._namespace_init_pid: int | None = None
        self._init_reply: dict[str, Any] = {}
        self._ready_received: bool = False
        self._untrusted_code_started: bool = False
        self._child_pgid: int | None = None
        self._lingering_pids: tuple[int, ...] = ()
        self._close_timed_out: bool = False
        self._close_protocol_failed: bool = False
        self._sandbox_violations: list[str] = []

        raw_child = handler_host._Child(
            mode.value,
            program=child_program_source(),
            tmp_size=tmp_size,
        )
        self._child = raw_child
        self._process = raw_child.process
        self._pid = raw_child.process.pid
        deadline = time.monotonic() + startup_timeout
        try:
            ready = self._receive_raw(deadline)
            if not ready.get("ready"):
                raise PackageHostError(
                    f"Isolated {role.value} child failed startup handshake: {ready!r}"
                )
            raw_pgid = ready.get("pgid")
            if isinstance(raw_pgid, int) and not isinstance(raw_pgid, bool) and raw_pgid > 0:
                self._child_pgid = raw_pgid
            self._ready_received = True
            if mode is IsolationMode.NAMESPACE:
                self._namespace_init_pid = self._enter_pid_namespace(deadline)
            self._transfer_and_init(
                files=files,
                entrypoints=entrypoints,
                max_unpacked_bytes=max_unpacked_bytes,
                deadline=deadline,
            )
        except BaseException:
            self.close()
            raise

    @property
    def is_alive(self) -> bool:
        return self._child is not None and self._child.process.poll() is None

    @property
    def pid(self) -> int | None:
        return self._pid

    @property
    def namespace_init_pid(self) -> int | None:
        return self._namespace_init_pid

    @property
    def started_at(self) -> float:
        return self._started_at

    @property
    def closed_at(self) -> float | None:
        return self._closed_at

    @property
    def process(self) -> subprocess.Popen[bytes] | None:
        return self._process

    @property
    def lingering_pids(self) -> tuple[int, ...]:
        return self._lingering_pids

    @property
    def close_timed_out(self) -> bool:
        return self._close_timed_out

    @property
    def close_protocol_failed(self) -> bool:
        return self._close_protocol_failed

    @property
    def lingering_processes_detected(self) -> bool:
        return (
            bool(self._lingering_pids)
            or self._close_timed_out
            or self._close_protocol_failed
        )

    @property
    def sandbox_violations(self) -> tuple[str, ...]:
        return tuple(self._sandbox_violations)

    @property
    def sandbox_violations_detected(self) -> bool:
        return bool(self._sandbox_violations)

    def _record_sandbox_violations(self, message: Any) -> None:
        if not isinstance(message, Mapping):
            return
        added = False
        raw_violations = message.get("sandbox_violations")
        if isinstance(raw_violations, list):
            for item in raw_violations:
                if (
                    isinstance(item, str)
                    and item
                    and len(self._sandbox_violations) < _MAX_RECORDED_SANDBOX_VIOLATIONS
                ):
                    if item not in self._sandbox_violations:
                        self._sandbox_violations.append(item)
                    added = True
        if not added and message.get("code") == "sandbox_violation":
            detail = str(message.get("error") or "sandbox_violation")
            if (
                len(self._sandbox_violations) < _MAX_RECORDED_SANDBOX_VIOLATIONS
                and detail not in self._sandbox_violations
            ):
                self._sandbox_violations.append(detail)

    def _require_alive(self) -> handler_host._Child:
        if self._child is None or self._child.process.poll() is not None:
            raise LifecycleError(f"Isolated {self.role.value} child is not running")
        return self._child

    def _send_raw(self, message: dict[str, Any]) -> None:
        child = self._require_alive()
        _ensure_plain_json(message, label="protocol message")
        try:
            child.send(message)
        except handler_host.HandlerHostError as exc:
            raise PackageHostError(str(exc)) from exc

    def _receive_raw(self, deadline: float) -> dict[str, Any]:
        child = self._require_alive()
        try:
            message = child.receive(deadline)
        except handler_host.HandlerTimeout as exc:
            raise ChildTimeoutError(str(exc)) from exc
        except handler_host.HandlerHostError as exc:
            raise PackageHostError(str(exc)) from exc
        self._record_sandbox_violations(message)
        return message

    def _request(
        self,
        message: dict[str, Any],
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        effective_timeout = self._default_timeout if timeout is None else timeout
        deadline = time.monotonic() + effective_timeout
        try:
            self._send_raw(message)
            return self._receive_raw(deadline)
        except ChildTimeoutError:
            self.close()
            raise
        except PackageHostError:
            if self._child is not None and self._child.process.poll() is not None:
                self.close()
            raise

    def _enter_pid_namespace(self, deadline: float) -> int:
        try:
            self._send_raw({"op": "enter_pid_namespace"})
            reply = self._receive_raw(deadline)
        except PackageHostError as exc:
            raise IsolationError(
                f"Isolated {self.role.value} child failed to enter PID namespace: {exc}"
            ) from exc
        if reply.get("ok") is not True:
            detail = reply.get("error") or reply
            raise IsolationError(
                f"Isolated {self.role.value} child refused PID namespace isolation: {detail}"
            )
        child_pid = reply.get("pid")
        init_pid = reply.get("init_pid")
        if (
            type(child_pid) is not int
            or child_pid != 1
            or reply.get("pid_namespace") is not True
            or reply.get("proc_mounted") is not True
            or type(init_pid) is not int
            or init_pid <= 0
            or init_pid == os.getpid()
            or init_pid == self._pid
        ):
            raise IsolationError(
                f"Isolated {self.role.value} child returned invalid PID namespace "
                f"handshake: {reply!r}"
            )
        return init_pid

    def _transfer_and_init(
        self,
        *,
        files: Mapping[str, bytes],
        entrypoints: Mapping[str, Any],
        max_unpacked_bytes: int,
        deadline: float,
    ) -> None:
        self._send_raw(
            {
                "op": "init_begin",
                "role": self.role.value,
                "max_unpacked_bytes": max_unpacked_bytes,
                "entrypoints": dict(entrypoints),
                "contracts_source": contracts_module_source(),
            }
        )
        begin_reply = self._receive_raw(deadline)
        if not begin_reply.get("ok"):
            raise PackageChildError(
                str(begin_reply.get("error") or "init_begin failed"),
                code=str(begin_reply.get("code") or "init_error"),
            )

        batch: list[dict[str, Any]] = []
        batch_bytes = 0

        def flush_batch() -> None:
            nonlocal batch, batch_bytes
            if not batch:
                return
            self._send_raw({"op": "init_files", "files": batch})
            reply = self._receive_raw(deadline)
            if not reply.get("ok"):
                code = str(reply.get("code") or "init_files_error")
                error_text = str(reply.get("error") or "init_files failed")
                if code == "package_too_large":
                    raise PackageSizeError(error_text)
                raise PackageChildError(error_text, code=code)
            batch = []
            batch_bytes = 0

        for rel_path, content in sorted(files.items()):
            if not content:
                batch.append({"path": rel_path, "content_b64": "", "append": False})
                continue
            offset = 0
            while offset < len(content):
                chunk = content[offset : offset + _FILE_CHUNK_BYTES]
                if batch and batch_bytes + len(chunk) > _FILE_CHUNK_BYTES:
                    flush_batch()
                batch.append(
                    {
                        "path": rel_path,
                        "content_b64": base64.b64encode(chunk).decode("ascii"),
                        "append": offset > 0,
                    }
                )
                batch_bytes += len(chunk)
                offset += len(chunk)
                if batch_bytes >= _FILE_CHUNK_BYTES:
                    flush_batch()
        flush_batch()

        try:
            self._untrusted_code_started = True
            self._send_raw({"op": "init_finish"})
            finish_reply = self._receive_raw(deadline)
        except PackageHostError as exc:
            if isinstance(exc, (ChildTimeoutError, PackageSizeError, PackageChildError)):
                raise
            raise PackageChildError(
                f"Isolated {self.role.value} child crashed during load: {exc}",
                code="child_crashed",
            ) from exc
        if not finish_reply.get("ok"):
            code = str(finish_reply.get("code") or "load_error")
            error_text = str(finish_reply.get("error") or "init_finish failed")
            if code == "package_too_large":
                raise PackageSizeError(error_text)
            raise PackageChildError(
                error_text,
                code=code,
                exception_type=(
                    str(finish_reply["exception_type"])
                    if "exception_type" in finish_reply
                    else None
                ),
            )
        self._init_reply = finish_reply

    def _sweep_process_mode_stragglers(
        self,
        *,
        root_pid: int,
        pre_close_descendants: Mapping[int, int],
        found_lingering: dict[int, int],
    ) -> None:
        if self._child_pgid == root_pid:
            _kill_pid_group(root_pid)
        tracked: dict[int, int] = dict(pre_close_descendants)
        tracked.update(found_lingering)

        deadline = time.monotonic() + _PROCESS_SWEEP_TIMEOUT_SECONDS
        while True:
            table = _read_proc_stat_table()
            if table is None:
                return
            to_kill: list[_ProcStatEntry] = _find_lingering_entries(
                table, root_pid=root_pid, include_group=True
            )
            seen_pids = {entry.pid for entry in to_kill}
            for entry in to_kill:
                found_lingering[entry.pid] = entry.starttime
                tracked[entry.pid] = entry.starttime
            for pid, expected_start in list(tracked.items()):
                entry = table.get(pid)
                if (
                    entry is None
                    or entry.state in ("Z", "X")
                    or (expected_start and entry.starttime != expected_start)
                ):
                    continue
                found_lingering[pid] = entry.starttime
                if pid not in seen_pids:
                    to_kill.append(entry)
                    seen_pids.add(pid)
            if not to_kill:
                return
            _kill_entries_sigkill(to_kill)
            if time.monotonic() >= deadline:
                return
            time.sleep(_INIT_POLL_INTERVAL_SECONDS)

    def close(self) -> None:
        child = self._child
        if child is None:
            return
        pre_close_descendants: dict[int, int] = {}
        found_lingering: dict[int, int] = {}
        root_pid = (
            self._namespace_init_pid
            if self.mode is IsolationMode.NAMESPACE
            else self._pid
        )
        try:
            graceful_timed_out = False
            close_reply: dict[str, Any] | None = None
            if self._ready_received and child.process.poll() is None:
                if self.mode is IsolationMode.PROCESS and root_pid is not None:
                    pre_table = _read_proc_stat_table()
                    if pre_table is not None:
                        for entry in _find_lingering_entries(
                            pre_table, root_pid=root_pid, include_group=True
                        ):
                            pre_close_descendants[entry.pid] = entry.starttime
                try:
                    child.send({"op": "close"})
                    close_reply = child.receive(
                        time.monotonic() + _GRACEFUL_CLOSE_TIMEOUT_SECONDS
                    )
                except handler_host.HandlerTimeout:
                    graceful_timed_out = True
                except (handler_host.HandlerHostError, OSError):
                    if self._untrusted_code_started:
                        self._close_protocol_failed = True

                if close_reply is not None:
                    self._record_sandbox_violations(close_reply)

                if not graceful_timed_out and close_reply is not None:
                    valid_handshake = (
                        isinstance(close_reply, dict)
                        and close_reply.get("ok") is True
                        and close_reply.get("awaiting_exit") is True
                    )
                    if not valid_handshake:
                        if self._untrusted_code_started:
                            self._close_protocol_failed = True
                    else:
                        proc_table = _read_proc_stat_table()
                        if proc_table is not None and root_pid is not None:
                            if (
                                child.process.poll() is not None
                                or not _is_root_alive_in_table(proc_table, root_pid)
                            ):
                                if self._untrusted_code_started:
                                    self._close_protocol_failed = True
                            else:
                                lingering_entries = _find_lingering_entries(
                                    proc_table,
                                    root_pid=root_pid,
                                    include_group=(self.mode is IsolationMode.PROCESS),
                                )
                                for entry in lingering_entries:
                                    found_lingering[entry.pid] = entry.starttime
                                post_table = _read_proc_stat_table()
                                if (
                                    post_table is not None
                                    and not _is_root_alive_in_table(post_table, root_pid)
                                ):
                                    if self._untrusted_code_started:
                                        self._close_protocol_failed = True
                                elif (
                                    self.mode is IsolationMode.PROCESS
                                    and lingering_entries
                                ):
                                    for _ in range(5):
                                        _kill_entries_sigkill(lingering_entries)
                                        rescan = _read_proc_stat_table()
                                        if rescan is None or not _is_root_alive_in_table(
                                            rescan, root_pid
                                        ):
                                            break
                                        lingering_entries = _find_lingering_entries(
                                            rescan,
                                            root_pid=root_pid,
                                            include_group=True,
                                        )
                                        for entry in lingering_entries:
                                            found_lingering[entry.pid] = entry.starttime
                                        if not lingering_entries:
                                            break
                                        time.sleep(_INIT_POLL_INTERVAL_SECONDS)
                        elif child.process.poll() is not None:
                            if self._untrusted_code_started:
                                self._close_protocol_failed = True

                        try:
                            child.send({"op": "terminate"})
                        except (handler_host.HandlerHostError, OSError):
                            pass

                if not graceful_timed_out and child.process.poll() is None:
                    try:
                        child.process.wait(timeout=_GRACEFUL_CLOSE_TIMEOUT_SECONDS)
                    except subprocess.TimeoutExpired:
                        graceful_timed_out = True
            if graceful_timed_out:
                self._close_timed_out = True
            if isinstance(close_reply, dict):
                raw_lingering = close_reply.get("lingering_pids")
                if isinstance(raw_lingering, list):
                    for pid in raw_lingering:
                        if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0:
                            found_lingering.setdefault(pid, 0)
            if child.process.poll() is None:
                if self.mode is IsolationMode.PROCESS and root_pid is not None:
                    proc_table = _read_proc_stat_table()
                    if proc_table is not None:
                        lingering_entries = _find_lingering_entries(
                            proc_table, root_pid=root_pid, include_group=True
                        )
                        for entry in lingering_entries:
                            found_lingering[entry.pid] = entry.starttime
                        _kill_entries_sigkill(lingering_entries)
                # Signal the outer supervisor with SIGTERM first so it kills PID 1
                # and waits until the entire PID namespace is reaped.
                try:
                    child.process.terminate()
                except ProcessLookupError:
                    pass
                try:
                    child.process.wait(timeout=_SUPERVISOR_TERM_TIMEOUT_SECONDS)
                except subprocess.TimeoutExpired:
                    pass
            child.close()
            if child.process.poll() is None:
                child.process.kill()
                child.process.wait()

            if self.mode is IsolationMode.PROCESS and root_pid is not None:
                self._sweep_process_mode_stragglers(
                    root_pid=root_pid,
                    pre_close_descendants=pre_close_descendants,
                    found_lingering=found_lingering,
                )

            if found_lingering:
                self._lingering_pids = tuple(sorted(found_lingering))
        finally:
            self._child = None

        if self._namespace_init_pid is not None:
            if not _wait_pid_dead(
                self._namespace_init_pid,
                timeout=_INIT_EXIT_TIMEOUT_SECONDS,
            ):
                raise LifecycleError(
                    f"Isolated {self.role.value} child PID namespace init "
                    f"(pid {self._namespace_init_pid}) is still alive after close"
                )

        self._closed_at = time.monotonic()
        if self._on_close is not None:
            self._on_close(self)

    def __enter__(self) -> _ManagedChild:
        return self

    def __exit__(self, *_exc_info: object) -> None:
        self.close()


class WorldChild(_ManagedChild):
    """Isolated child running ``World`` (and optional ``ToolPack``, ``EventSource``, ``Persona``)."""

    def __init__(
        self,
        *,
        mode: IsolationMode,
        payload: PackagePayload,
        tmp_size: str = DEFAULT_TMP_SIZE,
        startup_timeout: float = DEFAULT_STARTUP_TIMEOUT_SECONDS,
        call_timeout: float | None = None,
        on_close: Callable[[_ManagedChild], None] | None = None,
    ) -> None:
        assert payload.manifest.entrypoints is not None
        entrypoints = payload.manifest.entrypoints
        world_entrypoints: dict[str, Any] = {
            "world": entrypoints.world,
            "tools": list(entrypoints.tools),
        }
        if entrypoints.events is not None:
            world_entrypoints["events"] = entrypoints.events
        if entrypoints.persona is not None:
            world_entrypoints["persona"] = entrypoints.persona

        effective_timeout = (
            float(payload.manifest.limits.call_timeout_seconds)
            if call_timeout is None
            else call_timeout
        )
        super().__init__(
            role=ChildRole.WORLD,
            mode=mode,
            files=payload.world_files,
            entrypoints=world_entrypoints,
            max_unpacked_bytes=payload.max_unpacked_bytes,
            tmp_size=tmp_size,
            startup_timeout=startup_timeout,
            default_timeout=effective_timeout,
            on_close=on_close,
        )
        try:
            self._tools = _validate_tool_specs(self._init_reply.get("tools"))
        except BaseException:
            self.close()
            raise

    @property
    def tools(self) -> tuple[ToolSpec, ...]:
        return self._tools

    def list_tools(
        self,
        task: Task | None = None,
        *,
        timeout: float | None = None,
    ) -> tuple[ToolSpec, ...]:
        reply = self._request(
            {
                "op": "list_tools",
                "task": None if task is None else _encode_task(task, include_private=False),
            },
            timeout=timeout,
        )
        if not reply.get("ok"):
            raise PackageChildError(
                str(reply.get("error") or "list_tools failed"),
                code=str(reply.get("code") or "list_tools_error"),
                exception_type=reply.get("exception_type"),
            )
        return _validate_tool_specs(reply.get("tools"))

    def reset(
        self,
        task: Task,
        seed: int = 0,
        *,
        timeout: float | None = None,
    ) -> tuple[ToolSpec, ...]:
        reply = self._request(
            {
                "op": "reset",
                "task": _encode_task(task, include_private=False),
                "seed": seed,
            },
            timeout=timeout,
        )
        if not reply.get("ok"):
            raise PackageChildError(
                str(reply.get("error") or "world.reset failed"),
                code=str(reply.get("code") or "reset_error"),
                exception_type=reply.get("exception_type"),
            )
        return _validate_tool_specs(reply.get("tools"))

    def call_tool(
        self,
        name: str,
        arguments: Mapping[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> Any:
        reply = self._request(
            {
                "op": "call_tool",
                "name": name,
                "arguments": dict(arguments or {}),
            },
            timeout=timeout,
        )
        if not reply.get("ok"):
            raise ToolInvocationError(
                str(reply.get("error") or f"tool {name!r} failed"),
                tool_name=name,
                code=str(reply.get("code") or "tool_error"),
                exception_type=reply.get("exception_type"),
            )
        return reply.get("result")

    def state(self, *, timeout: float | None = None) -> Any:
        reply = self._request({"op": "state"}, timeout=timeout)
        if not reply.get("ok"):
            raise PackageChildError(
                str(reply.get("error") or "world.state failed"),
                code=str(reply.get("code") or "state_error"),
                exception_type=reply.get("exception_type"),
            )
        return reply.get("state")

    def events(
        self,
        task: Task,
        seed: int = 0,
        *,
        timeout: float | None = None,
    ) -> tuple[Event, ...]:
        reply = self._request(
            {
                "op": "events",
                "task": _encode_task(task, include_private=False),
                "seed": seed,
            },
            timeout=timeout,
        )
        if not reply.get("ok"):
            raise PackageChildError(
                str(reply.get("error") or "events failed"),
                code=str(reply.get("code") or "events_error"),
                exception_type=reply.get("exception_type"),
            )
        return _validate_events(reply.get("events"))

    def persona_opening(self, *, timeout: float | None = None) -> str:
        reply = self._request({"op": "persona_opening"}, timeout=timeout)
        if not reply.get("ok"):
            raise PackageChildError(
                str(reply.get("error") or "persona.opening failed"),
                code=str(reply.get("code") or "persona_error"),
                exception_type=reply.get("exception_type"),
            )
        text = reply.get("text")
        if not isinstance(text, str):
            raise PackageChildError(
                "World child returned non-string persona opening", code="persona_error"
            )
        return text

    def persona_reply(self, agent_text: str, *, timeout: float | None = None) -> str:
        reply = self._request(
            {"op": "persona_reply", "agent_text": agent_text},
            timeout=timeout,
        )
        if not reply.get("ok"):
            raise PackageChildError(
                str(reply.get("error") or "persona.reply failed"),
                code=str(reply.get("code") or "persona_error"),
                exception_type=reply.get("exception_type"),
            )
        text = reply.get("text")
        if not isinstance(text, str):
            raise PackageChildError(
                "World child returned non-string persona reply", code="persona_error"
            )
        return text

    def __enter__(self) -> WorldChild:
        return self


class VerifierChild(_ManagedChild):
    """Isolated child running ``EvidenceVerifier`` and ``TaskSource`` with full package files."""

    def __init__(
        self,
        *,
        mode: IsolationMode,
        payload: PackagePayload,
        tmp_size: str = DEFAULT_TMP_SIZE,
        startup_timeout: float = DEFAULT_STARTUP_TIMEOUT_SECONDS,
        verify_timeout: float = DEFAULT_VERIFY_TIMEOUT_SECONDS,
        world_child: WorldChild | None = None,
        on_close: Callable[[_ManagedChild], None] | None = None,
    ) -> None:
        if world_child is not None and (
            world_child.is_alive
            or (
                world_child.namespace_init_pid is not None
                and _is_pid_alive(world_child.namespace_init_pid)
            )
        ):
            raise LifecycleError(
                "Cannot start verifier child while world child is still alive; "
                "close the world child first"
            )
        assert payload.manifest.entrypoints is not None
        entrypoints = payload.manifest.entrypoints
        verifier_entrypoints: dict[str, Any] = {}
        if entrypoints.verifier is not None:
            verifier_entrypoints["verifier"] = entrypoints.verifier
        if entrypoints.tasks is not None:
            verifier_entrypoints["tasks"] = entrypoints.tasks

        super().__init__(
            role=ChildRole.VERIFIER,
            mode=mode,
            files=payload.verifier_files,
            entrypoints=verifier_entrypoints,
            max_unpacked_bytes=payload.max_unpacked_bytes,
            tmp_size=tmp_size,
            startup_timeout=startup_timeout,
            default_timeout=verify_timeout,
            on_close=on_close,
        )

    def splits(self, *, timeout: float | None = None) -> dict[str, int]:
        reply = self._request({"op": "splits"}, timeout=timeout)
        if not reply.get("ok"):
            raise PackageChildError(
                str(reply.get("error") or "TaskSource.splits failed"),
                code=str(reply.get("code") or "splits_error"),
                exception_type=reply.get("exception_type"),
            )
        raw_splits = reply.get("splits")
        if not isinstance(raw_splits, dict):
            raise PackageChildError(
                "Verifier child returned malformed splits mapping",
                code="invalid_splits",
            )
        splits: dict[str, int] = {}
        for split_name, count in raw_splits.items():
            if split_name not in _VALID_SPLITS:
                raise PackageChildError(
                    f"Unsupported split {split_name!r}", code="invalid_splits"
                )
            if isinstance(count, bool) or not isinstance(count, int) or count < 0:
                raise PackageChildError(
                    f"Invalid split count for {split_name!r}: {count!r}",
                    code="invalid_splits",
                )
            splits[split_name] = count
        return splits

    def task(
        self,
        split: str,
        index: int,
        *,
        timeout: float | None = None,
    ) -> Task:
        reply = self._request(
            {"op": "task", "split": split, "index": index},
            timeout=timeout,
        )
        if not reply.get("ok"):
            raise PackageChildError(
                str(reply.get("error") or f"TaskSource.task({split!r}, {index}) failed"),
                code=str(reply.get("code") or "task_error"),
                exception_type=reply.get("exception_type"),
            )
        return _decode_task(reply.get("task"))

    def verify(
        self,
        run: FinishedRun,
        *,
        timeout: float | None = None,
    ) -> VerificationOutcome:
        """Run ``EvidenceVerifier.verify`` and return ungraded on any failure or junk."""
        encoded_run = _encode_finished_run(run)
        try:
            reply = self._request({"op": "verify", "run": encoded_run}, timeout=timeout)
        except ChildTimeoutError as exc:
            return _ungraded_outcome(
                f"verifier timed out: {exc}",
                timed_out=True,
                errored=True,
            )
        except PackageHostError as exc:
            return _ungraded_outcome(
                f"verifier child failed: {exc}",
                timed_out=False,
                errored=True,
            )

        if not reply.get("ok"):
            reason = str(reply.get("error") or "verifier failed")
            return _ungraded_outcome(reason, timed_out=False, errored=True)

        return _outcome_from_raw_evidence(reply.get("evidence"))

    def __enter__(self) -> VerifierChild:
        return self


class ReferenceChild(_ManagedChild):
    """Isolated child running ``Reference.solve`` with host-mediated tool calls."""

    def __init__(
        self,
        *,
        mode: IsolationMode,
        payload: PackagePayload,
        tmp_size: str = DEFAULT_TMP_SIZE,
        startup_timeout: float = DEFAULT_STARTUP_TIMEOUT_SECONDS,
        call_timeout: float | None = None,
        on_close: Callable[[_ManagedChild], None] | None = None,
    ) -> None:
        assert payload.manifest.entrypoints is not None
        entrypoints = payload.manifest.entrypoints
        effective_timeout = (
            float(payload.manifest.limits.call_timeout_seconds)
            if call_timeout is None
            else call_timeout
        )
        super().__init__(
            role=ChildRole.REFERENCE,
            mode=mode,
            files=payload.verifier_files,
            entrypoints={"reference": entrypoints.reference},
            max_unpacked_bytes=payload.max_unpacked_bytes,
            tmp_size=tmp_size,
            startup_timeout=startup_timeout,
            default_timeout=effective_timeout,
            on_close=on_close,
        )

    def solve(
        self,
        task: Task,
        call_tool: Callable[[str, Mapping[str, Any]], Any],
        *,
        timeout: float | None = None,
        max_calls: int | None = None,
    ) -> None:
        effective_timeout = self._default_timeout if timeout is None else timeout
        call_cap = max(task.max_turns * 4, 20) if max_calls is None else max_calls
        deadline = time.monotonic() + effective_timeout
        calls_made = 0

        try:
            self._send_raw(
                {"op": "solve", "task": _encode_task(task, include_private=True)}
            )
            while True:
                message = self._receive_raw(deadline)
                if message.get("callback") == "tool_call":
                    calls_made += 1
                    if calls_made > call_cap:
                        self._send_raw(
                            {
                                "ok": False,
                                "error": f"reference exceeded max tool calls ({call_cap})",
                            }
                        )
                        continue
                    tool_name = message.get("name")
                    arguments = message.get("arguments", {})
                    if not isinstance(tool_name, str) or not isinstance(arguments, dict):
                        self._send_raw(
                            {"ok": False, "error": "malformed tool_call callback"}
                        )
                        continue
                    try:
                        result = call_tool(tool_name, arguments)
                    except PackageChildError as exc:
                        self._send_raw({"ok": False, "error": str(exc)})
                    else:
                        self._send_raw({"ok": True, "result": result})
                    continue

                if not message.get("ok"):
                    raise PackageChildError(
                        str(message.get("error") or "Reference.solve failed"),
                        code=str(message.get("code") or "reference_error"),
                        exception_type=message.get("exception_type"),
                    )
                return
        except ChildTimeoutError:
            self.close()
            raise

    def __enter__(self) -> ReferenceChild:
        return self


class PackageHost:
    """Coordinator for the two isolated child lifecycles of a ``python_wheel`` package."""

    def __init__(
        self,
        payload: PackagePayload,
        *,
        hosted: bool | None = None,
        environ: Mapping[str, str] | None = None,
        tmp_size: str = DEFAULT_TMP_SIZE,
        call_timeout: float | None = None,
        verify_timeout: float = DEFAULT_VERIFY_TIMEOUT_SECONDS,
        startup_timeout: float = DEFAULT_STARTUP_TIMEOUT_SECONDS,
    ) -> None:
        self._payload = payload
        self._hosted = hosted
        self._environ = None if environ is None else dict(environ)
        self._isolation_mode = resolve_isolation_mode(hosted=hosted, environ=environ)
        self._tmp_size = tmp_size
        self._call_timeout = (
            float(payload.manifest.limits.call_timeout_seconds)
            if call_timeout is None
            else call_timeout
        )
        self._verify_timeout = verify_timeout
        self._startup_timeout = startup_timeout

        self._world_child: WorldChild | None = None
        self._verifier_child: VerifierChild | None = None
        self._reference_child: ReferenceChild | None = None
        self._last_world_process: subprocess.Popen[bytes] | None = None
        self._last_world_init_pid: int | None = None
        self._last_reference_init_pid: int | None = None
        self._last_world_closed_at: float | None = None
        self._last_verifier_started_at: float | None = None
        self._lingering_roles: list[str] = []
        self._sandbox_violations: list[str] = []
        self._sandbox_violation_roles: list[str] = []

    @classmethod
    def from_directory(
        cls,
        root: str | Path,
        *,
        manifest: EnvPackageManifest | None = None,
        max_unpacked_bytes: int = MAX_UNPACKED_PACKAGE_BYTES,
        **kwargs: Any,
    ) -> PackageHost:
        payload = PackagePayload.from_directory(
            root,
            manifest=manifest,
            max_unpacked_bytes=max_unpacked_bytes,
        )
        return cls(payload, **kwargs)

    @classmethod
    def from_packed(
        cls,
        packed: PackedPackage,
        *,
        max_unpacked_bytes: int = MAX_UNPACKED_PACKAGE_BYTES,
        **kwargs: Any,
    ) -> PackageHost:
        payload = PackagePayload.from_packed(
            packed, max_unpacked_bytes=max_unpacked_bytes
        )
        return cls(payload, **kwargs)

    @classmethod
    def from_loaded(
        cls,
        loaded: LoadedPackage,
        *,
        max_unpacked_bytes: int = MAX_UNPACKED_PACKAGE_BYTES,
        **kwargs: Any,
    ) -> PackageHost:
        payload = PackagePayload.from_loaded(
            loaded, max_unpacked_bytes=max_unpacked_bytes
        )
        return cls(payload, **kwargs)

    @classmethod
    def from_archive(
        cls,
        archive_path: str | Path,
        *,
        expected_digest: str | None = None,
        max_unpacked_bytes: int = MAX_UNPACKED_PACKAGE_BYTES,
        **kwargs: Any,
    ) -> PackageHost:
        payload = PackagePayload.from_archive(
            archive_path,
            expected_digest=expected_digest,
            max_unpacked_bytes=max_unpacked_bytes,
        )
        return cls(payload, **kwargs)

    @property
    def payload(self) -> PackagePayload:
        return self._payload

    @property
    def manifest(self) -> EnvPackageManifest:
        return self._payload.manifest

    @property
    def isolation_mode(self) -> IsolationMode:
        return self._isolation_mode

    @property
    def world_alive(self) -> bool:
        return self._world_child is not None and self._world_child.is_alive

    @property
    def verifier_alive(self) -> bool:
        return self._verifier_child is not None and self._verifier_child.is_alive

    @property
    def last_world_closed_at(self) -> float | None:
        return self._last_world_closed_at

    @property
    def last_verifier_started_at(self) -> float | None:
        return self._last_verifier_started_at

    @property
    def lingering_processes_detected(self) -> bool:
        return bool(self._lingering_roles)

    @property
    def lingering_roles(self) -> tuple[str, ...]:
        return tuple(self._lingering_roles)

    @property
    def sandbox_violations(self) -> tuple[str, ...]:
        collected = list(self._sandbox_violations)
        for active in (self._world_child, self._verifier_child, self._reference_child):
            if active is None:
                continue
            for item in active.sandbox_violations:
                if item not in collected:
                    collected.append(item)
        return tuple(collected)

    @property
    def sandbox_violation_roles(self) -> tuple[str, ...]:
        roles = list(self._sandbox_violation_roles)
        for active in (self._world_child, self._verifier_child, self._reference_child):
            if (
                active is not None
                and active.sandbox_violations_detected
                and active.role.value not in roles
            ):
                roles.append(active.role.value)
        return tuple(roles)

    @property
    def sandbox_violations_detected(self) -> bool:
        return bool(self.sandbox_violations)

    def _current_isolation_mode(self) -> IsolationMode:
        return resolve_isolation_mode(hosted=self._hosted, environ=self._environ)

    def _record_child_signals(self, child: _ManagedChild) -> None:
        if (
            child.lingering_processes_detected
            and child.role.value not in self._lingering_roles
        ):
            self._lingering_roles.append(child.role.value)
        if child.sandbox_violations_detected:
            if child.role.value not in self._sandbox_violation_roles:
                self._sandbox_violation_roles.append(child.role.value)
            for item in child.sandbox_violations:
                if (
                    len(self._sandbox_violations) < _MAX_RECORDED_SANDBOX_VIOLATIONS
                    and item not in self._sandbox_violations
                ):
                    self._sandbox_violations.append(item)

    def _on_world_closed(self, child: _ManagedChild) -> None:
        self._last_world_closed_at = child.closed_at
        self._record_child_signals(child)
        if self._world_child is child:
            self._world_child = None

    def _on_verifier_closed(self, child: _ManagedChild) -> None:
        self._record_child_signals(child)
        if self._verifier_child is child:
            self._verifier_child = None

    def _on_reference_closed(self, child: _ManagedChild) -> None:
        self._record_child_signals(child)
        if self._reference_child is child:
            self._reference_child = None

    def _assert_world_dead(self) -> None:
        if self.world_alive:
            raise LifecycleError(
                "Cannot start verifier child while world child is still alive; "
                "close the world child first"
            )
        if (
            self._last_world_process is not None
            and self._last_world_process.poll() is None
        ):
            raise LifecycleError(
                "Previous world child OS process has not terminated yet"
            )
        if (
            self._last_world_init_pid is not None
            and _is_pid_alive(self._last_world_init_pid)
        ):
            raise LifecycleError(
                "Previous world child PID namespace init process has not terminated yet"
            )
        if self._reference_child is not None and self._reference_child.is_alive:
            raise LifecycleError(
                "Cannot start verifier child while reference child is still alive; "
                "close the reference child first"
            )
        if (
            self._last_reference_init_pid is not None
            and _is_pid_alive(self._last_reference_init_pid)
        ):
            raise LifecycleError(
                "Previous reference child PID namespace init process has not terminated yet"
            )

    def open_world(
        self,
        *,
        startup_timeout: float | None = None,
        call_timeout: float | None = None,
    ) -> WorldChild:
        if self.world_alive:
            raise LifecycleError("A world child is already running for this host")
        if self.verifier_alive:
            raise LifecycleError(
                "Cannot start world child while verifier child is still alive"
            )
        mode = self._current_isolation_mode()
        world = WorldChild(
            mode=mode,
            payload=self._payload,
            tmp_size=self._tmp_size,
            startup_timeout=(
                self._startup_timeout if startup_timeout is None else startup_timeout
            ),
            call_timeout=self._call_timeout if call_timeout is None else call_timeout,
            on_close=self._on_world_closed,
        )
        self._world_child = world
        self._last_world_process = world.process
        self._last_world_init_pid = world.namespace_init_pid
        return world

    def close_world(self) -> None:
        if self._world_child is not None:
            self._world_child.close()

    def open_verifier(
        self,
        *,
        startup_timeout: float | None = None,
        verify_timeout: float | None = None,
    ) -> VerifierChild:
        self._assert_world_dead()
        if self.verifier_alive:
            raise LifecycleError("A verifier child is already running for this host")
        mode = self._current_isolation_mode()
        verifier = VerifierChild(
            mode=mode,
            payload=self._payload,
            tmp_size=self._tmp_size,
            startup_timeout=(
                self._startup_timeout if startup_timeout is None else startup_timeout
            ),
            verify_timeout=(
                self._verify_timeout if verify_timeout is None else verify_timeout
            ),
            world_child=self._world_child,
            on_close=self._on_verifier_closed,
        )
        self._verifier_child = verifier
        self._last_verifier_started_at = verifier.started_at
        return verifier

    def close_verifier(self) -> None:
        if self._verifier_child is not None:
            self._verifier_child.close()

    def verify_episode(
        self,
        run: FinishedRun,
        *,
        timeout: float | None = None,
    ) -> VerificationOutcome:
        """Start a fresh verifier child strictly after the world is dead and grade ``run``."""
        self._assert_world_dead()
        if self.verifier_alive:
            raise LifecycleError("A verifier child is already running for this host")
        mode = self._current_isolation_mode()
        effective_timeout = self._verify_timeout if timeout is None else timeout
        verifier: VerifierChild | None = None
        try:
            verifier = VerifierChild(
                mode=mode,
                payload=self._payload,
                tmp_size=self._tmp_size,
                startup_timeout=self._startup_timeout,
                verify_timeout=effective_timeout,
                world_child=self._world_child,
                on_close=self._on_verifier_closed,
            )
            self._verifier_child = verifier
            self._last_verifier_started_at = verifier.started_at
            return verifier.verify(run, timeout=effective_timeout)
        except (IsolationError, LifecycleError, PackageSizeError):
            raise
        except ChildTimeoutError as exc:
            return _ungraded_outcome(
                f"verifier timed out: {exc}",
                timed_out=True,
                errored=True,
            )
        except PackageChildError as exc:
            return _ungraded_outcome(
                f"verifier failed to load: {exc}",
                timed_out=False,
                errored=True,
            )
        finally:
            if verifier is not None:
                verifier.close()

    def load_splits(self, *, timeout: float | None = None) -> dict[str, int]:
        with self.open_verifier() as verifier:
            return verifier.splits(timeout=timeout)

    def load_task(
        self,
        split: str,
        index: int,
        *,
        timeout: float | None = None,
    ) -> Task:
        with self.open_verifier() as verifier:
            return verifier.task(split, index, timeout=timeout)

    def run_nop_episode(
        self,
        task: Task,
        *,
        seed: int = 0,
        call_timeout: float | None = None,
        verify_timeout: float | None = None,
    ) -> EpisodeResult:
        """Reset world, make zero tool calls, kill world, then grade in verifier child."""
        with self.open_world(call_timeout=call_timeout) as world:
            active_tools = world.reset(task, seed, timeout=call_timeout)
            final_state = world.state(timeout=call_timeout)
        run = FinishedRun(task=task, state=final_state, calls=(), messages=())
        outcome = self.verify_episode(run, timeout=verify_timeout)
        return EpisodeResult(run=run, outcome=outcome, tools=active_tools)

    def run_reference_episode(
        self,
        task: Task,
        *,
        seed: int = 0,
        call_timeout: float | None = None,
        verify_timeout: float | None = None,
        max_calls: int | None = None,
    ) -> EpisodeResult:
        """Drive world via isolated ``Reference.solve``, kill both, then grade in verifier child."""
        mode = self._current_isolation_mode()
        calls: list[ToolCall] = []
        reference_error: str | None = None

        with self.open_world(call_timeout=call_timeout) as world:
            active_tools = world.reset(task, seed, timeout=call_timeout)
            reference = ReferenceChild(
                mode=mode,
                payload=self._payload,
                tmp_size=self._tmp_size,
                startup_timeout=self._startup_timeout,
                call_timeout=self._call_timeout if call_timeout is None else call_timeout,
                on_close=self._on_reference_closed,
            )
            self._reference_child = reference
            self._last_reference_init_pid = reference.namespace_init_pid
            try:

                def _forward_tool_call(
                    tool_name: str,
                    arguments: Mapping[str, Any],
                ) -> Any:
                    try:
                        result = world.call_tool(
                            tool_name, arguments, timeout=call_timeout
                        )
                    except PackageChildError as exc:
                        calls.append(
                            ToolCall(
                                name=tool_name,
                                arguments=dict(arguments),
                                result=None,
                                error=str(exc),
                            )
                        )
                        raise
                    calls.append(
                        ToolCall(
                            name=tool_name,
                            arguments=dict(arguments),
                            result=result,
                            error=None,
                        )
                    )
                    return result

                try:
                    reference.solve(
                        task,
                        _forward_tool_call,
                        timeout=call_timeout,
                        max_calls=max_calls,
                    )
                except (PackageChildError, ChildTimeoutError) as exc:
                    reference_error = str(exc)
            finally:
                reference.close()

            final_state = world.state(timeout=call_timeout)

        run = FinishedRun(
            task=task,
            state=final_state,
            calls=tuple(calls),
            messages=(),
        )
        outcome = self.verify_episode(run, timeout=verify_timeout)
        return EpisodeResult(
            run=run,
            outcome=outcome,
            tools=active_tools,
            reference_error=reference_error,
        )

    def close(self) -> None:
        if self._reference_child is not None:
            self._reference_child.close()
        if self._world_child is not None:
            self._world_child.close()
        if self._verifier_child is not None:
            self._verifier_child.close()

    def __enter__(self) -> PackageHost:
        return self

    def __exit__(self, *_exc_info: object) -> None:
        self.close()
