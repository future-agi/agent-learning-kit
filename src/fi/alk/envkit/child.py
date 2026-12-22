"""Isolated child program for running envkit packages over JSON lines.

Executed via ``python -I -c <source>`` inside ``handler_host._Child``.
Imports strictly Python standard library modules only and stays well under 100 KiB.
"""

from __future__ import annotations

import base64
import ctypes
import importlib
import inspect
import json
import math
import os
import shutil
import signal
import sys
import tempfile
import types
import zipfile
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path, PurePosixPath
from typing import Any, Final, TextIO

HARD_MAX_UNPACKED_BYTES: Final[int] = 64 * 1024 * 1024
_CLONE_NEWPID: Final[int] = 0x20000000
_PR_SET_PDEATHSIG: Final[int] = 1
_PR_CAPBSET_DROP: Final[int] = 24
_CAP_SETPCAP: Final[int] = 8
_CAP_SYS_ADMIN: Final[int] = 21
_LINUX_CAPABILITY_VERSION_3: Final[int] = 0x20080522
_MS_NOSUID: Final[int] = 2
_MS_NODEV: Final[int] = 4
_MS_NOEXEC: Final[int] = 8
_NATIVE_EXT_SUFFIXES: Final[tuple[str, ...]] = (".so", ".pyd", ".dylib", ".dll")
_VALID_SPLITS: Final[frozenset[str]] = frozenset({"train", "validation", "test"})
_UNTRUSTED_ERRORS: Final[tuple[type[BaseException], ...]] = (
    Exception,
    SystemExit,
    KeyboardInterrupt,
    GeneratorExit,
)
_ROLE_WORLD: Final[str] = "world"
_ROLE_VERIFIER: Final[str] = "verifier"
_ROLE_REFERENCE: Final[str] = "reference"
_VALID_ROLES: Final[frozenset[str]] = frozenset(
    {_ROLE_WORLD, _ROLE_VERIFIER, _ROLE_REFERENCE}
)
_CONTRACT_EXPORTS: Final[tuple[str, ...]] = (
    "API_VERSION",
    "JSON",
    "Event",
    "EventSource",
    "Evidence",
    "EvidenceVerifier",
    "FinishedRun",
    "Persona",
    "Reference",
    "Task",
    "TaskSource",
    "ToolCall",
    "ToolPack",
    "ToolSpec",
    "World",
    "tool",
)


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


def _install_extensions_shim(contracts_source: str) -> types.ModuleType:
    """Expose authoritative `fi.alk.extensions` contracts and block all other `fi.*` imports."""
    fi_pkg = types.ModuleType("fi")
    fi_pkg.__path__ = []
    alk_pkg = types.ModuleType("fi.alk")
    alk_pkg.__path__ = []
    ext_pkg = types.ModuleType("fi.alk.extensions")
    ext_pkg.__path__ = []
    contracts_mod = types.ModuleType("fi.alk.extensions.contracts")
    contracts_mod.__package__ = "fi.alk.extensions"
    contracts_mod.__file__ = "fi/alk/extensions/contracts.py"

    ext_pkg.contracts = contracts_mod  # type: ignore[attr-defined]
    alk_pkg.extensions = ext_pkg  # type: ignore[attr-defined]
    fi_pkg.alk = alk_pkg  # type: ignore[attr-defined]

    for existing in list(sys.modules):
        if existing == "fi" or existing.startswith("fi."):
            del sys.modules[existing]
    sys.modules["fi"] = fi_pkg
    sys.modules["fi.alk"] = alk_pkg
    sys.modules["fi.alk.extensions"] = ext_pkg
    sys.modules["fi.alk.extensions.contracts"] = contracts_mod

    exec(  # noqa: S102 - authoritative fi.alk.extensions.contracts source from host
        compile(contracts_source, "fi/alk/extensions/contracts.py", "exec"),
        contracts_mod.__dict__,
    )

    for attr_name in _CONTRACT_EXPORTS:
        setattr(ext_pkg, attr_name, getattr(contracts_mod, attr_name))
    ext_pkg.__all__ = list(_CONTRACT_EXPORTS)  # type: ignore[attr-defined]
    return contracts_mod


# --- Package unpacking & validation --------------------------------------------------


def _validate_relative_path(raw_path: Any) -> str:
    if not isinstance(raw_path, str) or not raw_path:
        raise ValueError("file path must be a non-empty string")
    if any(ord(char) < 32 for char in raw_path):
        raise ValueError(f"file path contains control characters: {raw_path!r}")
    if raw_path.startswith("/") or raw_path.endswith("/") or "\\" in raw_path:
        raise ValueError(f"file path must be a relative POSIX path: {raw_path!r}")
    parsed = PurePosixPath(raw_path)
    parts = parsed.parts
    if (
        parsed.is_absolute()
        or not parts
        or ".." in parts
        or parsed.as_posix() != raw_path
    ):
        raise ValueError(f"unsafe file path: {raw_path!r}")
    if parts[0] == "fi" or (parts[0] == "src" and len(parts) > 1 and parts[1] == "fi"):
        raise ValueError(f"reserved namespace path is not allowed: {raw_path!r}")
    return raw_path


def _validate_wheel(wheel_path: Path, *, remaining_budget: int) -> int:
    if not zipfile.is_zipfile(wheel_path):
        raise ValueError(f"invalid wheel archive: {wheel_path.name!r}")
    uncompressed = 0
    with zipfile.ZipFile(wheel_path, mode="r") as archive:
        for info in archive.infolist():
            member_name = info.filename
            if member_name.endswith("/"):
                continue
            _validate_relative_path(member_name)
            lowered = member_name.lower()
            if any(lowered.endswith(suffix) for suffix in _NATIVE_EXT_SUFFIXES):
                raise ValueError(
                    f"native extension not allowed in wheel {wheel_path.name!r}: {member_name!r}"
                )
            uncompressed += max(0, info.file_size)
            if uncompressed > remaining_budget:
                raise OverflowError("unpacked wheel size exceeds 64 MiB limit")
    return uncompressed


def _load_entrypoint(spec: str) -> Any:
    if not isinstance(spec, str) or ":" not in spec:
        raise ValueError(f"invalid entrypoint {spec!r}")
    module_name, attr_path = spec.split(":", 1)
    if module_name == "fi" or module_name.startswith("fi."):
        raise ImportError(f"importing reserved namespace {module_name!r} is forbidden")
    target: Any = importlib.import_module(module_name)
    for attr in attr_path.split("."):
        target = getattr(target, attr)
    return target


def _instantiate(entrypoint: Any, expected_type: type[Any], *args: Any) -> Any:
    if isinstance(entrypoint, type):
        instance = entrypoint(*args)
    elif callable(entrypoint):
        instance = entrypoint(*args)
    else:
        instance = entrypoint
    if not isinstance(instance, expected_type):
        raise TypeError(
            f"expected {expected_type.__name__}, got {type(instance).__name__}"
        )
    return instance


def _collect_tools(
    instance: Any,
    tool_spec_type: type[Any],
) -> list[tuple[Any, Callable[..., Any]]]:
    found: list[tuple[Any, Callable[..., Any]]] = []
    seen_attrs: set[str] = set()
    for cls in type(instance).__mro__:
        for attr_name, raw_value in cls.__dict__.items():
            if attr_name in seen_attrs:
                continue
            seen_attrs.add(attr_name)
            spec = getattr(raw_value, "__alk_tool__", None)
            if isinstance(spec, tool_spec_type):
                found.append((spec, getattr(instance, attr_name)))
    return found


def _decode_task(raw: Any, *, task_type: type[Any], strip_private: bool) -> Any:
    if not isinstance(raw, dict):
        raise ValueError("task payload must be an object")
    split = raw.get("split")
    if split not in _VALID_SPLITS:
        raise ValueError(f"invalid task split: {split!r}")
    task_id = raw.get("id")
    prompt = raw.get("prompt")
    data = raw.get("data", {})
    private = {} if strip_private else raw.get("private", {})
    max_turns = raw.get("max_turns", 20)
    if not isinstance(task_id, str) or not task_id:
        raise ValueError("task.id must be a non-empty string")
    if not isinstance(prompt, str):
        raise ValueError("task.prompt must be a string")
    if not isinstance(data, dict) or not _is_plain_json(data):
        raise ValueError("task.data must be a plain JSON object")
    if not isinstance(private, dict) or not _is_plain_json(private):
        raise ValueError("task.private must be a plain JSON object")
    if isinstance(max_turns, bool) or not isinstance(max_turns, int) or max_turns < 1:
        raise ValueError("task.max_turns must be a positive integer")
    return task_type(
        id=task_id,
        split=split,
        prompt=prompt,
        data=dict(data),
        private={} if strip_private else dict(private),
        max_turns=max_turns,
    )


def _encode_task(task: Any, *, task_type: type[Any]) -> dict[str, Any]:
    if not isinstance(task, task_type):
        raise TypeError(f"TaskSource returned {type(task).__name__} instead of Task")
    if not isinstance(task.id, str) or not task.id:
        raise ValueError("Task.id must be a non-empty string")
    if task.split not in _VALID_SPLITS:
        raise ValueError(f"Task.split invalid: {task.split!r}")
    if not isinstance(task.prompt, str):
        raise ValueError("Task.prompt must be a string")
    data = dict(task.data)
    private = dict(task.private)
    if not _is_plain_json(data):
        raise ValueError("Task.data must be plain JSON")
    if not _is_plain_json(private):
        raise ValueError("Task.private must be plain JSON")
    if isinstance(task.max_turns, bool) or not isinstance(task.max_turns, int) or task.max_turns < 1:
        raise ValueError("Task.max_turns must be a positive integer")
    return {
        "id": task.id,
        "split": task.split,
        "prompt": task.prompt,
        "data": data,
        "private": private,
        "max_turns": task.max_turns,
    }


def _decode_finished_run(raw: Any, *, contracts: types.ModuleType) -> Any:
    if not isinstance(raw, dict):
        raise ValueError("run payload must be an object")
    task = _decode_task(raw.get("task"), task_type=contracts.Task, strip_private=False)
    state = raw.get("state")
    if not _is_plain_json(state):
        raise ValueError("run.state must be plain JSON")
    raw_calls = raw.get("calls", [])
    if not isinstance(raw_calls, list):
        raise ValueError("run.calls must be a list")
    calls: list[Any] = []
    for item in raw_calls:
        if not isinstance(item, dict):
            raise ValueError("each ToolCall must be an object")
        name = item.get("name")
        arguments = item.get("arguments", {})
        result = item.get("result")
        error = item.get("error")
        if not isinstance(name, str) or not isinstance(arguments, dict):
            raise ValueError("malformed ToolCall entry")
        if not _is_plain_json(arguments) or not _is_plain_json(result):
            raise ValueError("ToolCall arguments and result must be plain JSON")
        calls.append(
            contracts.ToolCall(
                name=name,
                arguments=dict(arguments),
                result=result,
                error=None if error is None else str(error),
            )
        )
    raw_messages = raw.get("messages", [])
    if not isinstance(raw_messages, list):
        raise ValueError("run.messages must be a list")
    messages: list[dict[str, str]] = []
    for msg in raw_messages:
        if not isinstance(msg, dict):
            raise ValueError("each message must be an object")
        messages.append({str(key): str(val) for key, val in msg.items()})
    return contracts.FinishedRun(
        task=task, state=state, calls=tuple(calls), messages=tuple(messages)
    )


def _encode_evidence(
    raw_evidence: Any,
    *,
    evidence_type: type[Any],
) -> tuple[str | None, dict[str, Any] | None]:
    if raw_evidence is None:
        return "verifier returned None instead of Evidence", None
    if not isinstance(raw_evidence, evidence_type):
        return (
            f"verifier returned {type(raw_evidence).__name__} instead of Evidence",
            None,
        )
    passed = raw_evidence.passed
    if passed is not None and type(passed) is not bool:
        return (
            f"Evidence.passed must be bool or None, got {type(passed).__name__}",
            None,
        )
    if not isinstance(raw_evidence.world_state, Mapping):
        return "Evidence.world_state must be a mapping", None
    world_state = dict(raw_evidence.world_state)
    if not _is_plain_json(world_state):
        return "Evidence.world_state must be plain JSON", None
    if not isinstance(raw_evidence.components, Mapping):
        return "Evidence.components must be a mapping", None
    components: dict[str, float] = {}
    for key, value in raw_evidence.components.items():
        if type(key) is not str:
            return "Evidence.components keys must be strings", None
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return f"Evidence.components[{key!r}] must be a number", None
        numeric = float(value)
        if not math.isfinite(numeric) or numeric < 0.0 or numeric > 1.0:
            return f"Evidence.components[{key!r}] must be finite in [0.0, 1.0]", None
        components[key] = numeric
    if not isinstance(raw_evidence.reason, str):
        return "Evidence.reason must be a string", None
    return None, {
        "passed": passed,
        "world_state": world_state,
        "components": components,
        "reason": raw_evidence.reason,
    }


# --- Child session loop --------------------------------------------------------------


def _ok(**fields: Any) -> dict[str, Any]:
    return {"ok": True, **fields}


def _err(
    code: str,
    message: str,
    *,
    exception_type: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {"ok": False, "code": code, "error": message}
    if exception_type is not None:
        payload["exception_type"] = exception_type
    return payload


class _CapUserHeader(ctypes.Structure):
    _fields_ = [("version", ctypes.c_uint32), ("pid", ctypes.c_int)]


class _CapUserData(ctypes.Structure):
    _fields_ = [
        ("effective", ctypes.c_uint32),
        ("permitted", ctypes.c_uint32),
        ("inheritable", ctypes.c_uint32),
    ]


def _load_libc() -> ctypes.CDLL:
    libc = ctypes.CDLL(None, use_errno=True)
    libc.unshare.argtypes = [ctypes.c_int]
    libc.unshare.restype = ctypes.c_int
    libc.prctl.argtypes = [
        ctypes.c_int,
        ctypes.c_ulong,
        ctypes.c_ulong,
        ctypes.c_ulong,
        ctypes.c_ulong,
    ]
    libc.prctl.restype = ctypes.c_int
    libc.mount.argtypes = [
        ctypes.c_char_p,
        ctypes.c_char_p,
        ctypes.c_char_p,
        ctypes.c_ulong,
        ctypes.c_void_p,
    ]
    libc.mount.restype = ctypes.c_int
    libc.capset.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    libc.capset.restype = ctypes.c_int
    return libc


def _drop_all_capabilities(libc: ctypes.CDLL) -> None:
    for cap in (_CAP_SYS_ADMIN, _CAP_SETPCAP):
        ctypes.set_errno(0)
        if libc.prctl(_PR_CAPBSET_DROP, cap, 0, 0, 0) != 0:
            err_num = ctypes.get_errno()
            raise OSError(
                err_num,
                f"prctl(PR_CAPBSET_DROP, {cap}) failed: {os.strerror(err_num)} (errno={err_num})",
            )
    header = _CapUserHeader(_LINUX_CAPABILITY_VERSION_3, 0)
    data = (_CapUserData * 2)()
    ctypes.set_errno(0)
    if libc.capset(ctypes.byref(header), ctypes.byref(data)) != 0:
        err_num = ctypes.get_errno()
        raise OSError(
            err_num,
            f"capset(0) failed: {os.strerror(err_num)} (errno={err_num})",
        )


def _read_exact_fd(fd: int, size: int) -> bytes:
    chunks: list[bytes] = []
    remaining = size
    while remaining > 0:
        try:
            chunk = os.read(fd, remaining)
        except InterruptedError:
            continue
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _read_all_fd(fd: int) -> bytes:
    chunks: list[bytes] = []
    while True:
        try:
            chunk = os.read(fd, 4096)
        except InterruptedError:
            continue
        if not chunk:
            break
        chunks.append(chunk)
    return b"".join(chunks)


def _write_all_fd(fd: int, data: bytes) -> None:
    view = memoryview(data)
    written = 0
    while written < len(data):
        try:
            count = os.write(fd, view[written:])
        except InterruptedError:
            continue
        written += count


def _reap_child_pid(child_pid: int) -> int:
    while True:
        try:
            _, wait_status = os.waitpid(child_pid, 0)
            return wait_status
        except InterruptedError:
            continue
        except ChildProcessError:
            return 0


class _ChildSession:
    def __init__(
        self,
        *,
        package_root: Path,
        proto_in: TextIO,
        proto_out: TextIO,
    ) -> None:
        self.package_root = package_root.resolve()
        self.proto_in = proto_in
        self.proto_out = proto_out
        self.contracts: types.ModuleType | None = None
        self.role: str | None = None
        self.entrypoints: dict[str, Any] = {}
        self.max_unpacked_bytes: int = HARD_MAX_UNPACKED_BYTES
        self.total_unpacked_bytes: int = 0
        self.initialized: bool = False
        self.closed: bool = False
        self.pid_namespace_entered: bool = False

        # World role state
        self.world: Any = None
        self.tool_specs: dict[str, Any] = {}
        self.tool_callables: dict[str, Callable[..., Any]] = {}
        self.tool_order: list[str] = []
        self.active_tool_names: list[str] = []
        self.event_source: Any = None
        self.persona_factory: Any = None
        self.persona: Any = None

        # Verifier role state
        self.verifier: Any = None
        self.task_source: Any = None

        # Reference role state
        self.reference: Any = None

    def send(self, message: dict[str, Any]) -> None:
        self.proto_out.write(json.dumps(message, allow_nan=False) + "\n")
        self.proto_out.flush()

    def receive(self) -> dict[str, Any] | None:
        line = self.proto_in.readline()
        if not line:
            return None
        parsed = json.loads(line)
        if not isinstance(parsed, dict):
            raise ValueError("protocol message must be a JSON object")
        return parsed

    def _cleanup_files(self) -> None:
        shutil.rmtree(self.package_root, ignore_errors=True)

    def _close_persona(self) -> None:
        if self.persona is not None:
            try:
                self.persona.close()
            except _UNTRUSTED_ERRORS:
                pass
            self.persona = None

    def _handle_enter_pid_namespace(self) -> dict[str, Any] | None:
        if self.role is not None or self.initialized:
            return _err(
                "protocol_error",
                "enter_pid_namespace must be called before init_begin",
            )
        if self.pid_namespace_entered:
            return _err("protocol_error", "enter_pid_namespace already called")
        if sys.platform != "linux":
            return _err(
                "unsupported_platform",
                f"PID namespace isolation requires Linux, got {sys.platform!r}",
            )

        try:
            libc = _load_libc()
        except (OSError, AttributeError) as exc:
            return _err("pid_namespace_error", f"failed to load libc syscalls: {exc}")

        ctypes.set_errno(0)
        if libc.unshare(_CLONE_NEWPID) != 0:
            err_num = ctypes.get_errno()
            return _err(
                "pid_namespace_error",
                f"unshare(CLONE_NEWPID) failed: {os.strerror(err_num)} (errno={err_num})",
            )

        sync_read_fd, sync_write_fd = os.pipe()
        status_read_fd, status_write_fd = os.pipe()
        go_read_fd, go_write_fd = os.pipe()

        self.proto_out.flush()
        sys.stderr.flush()

        try:
            child_pid = os.fork()
        except OSError as exc:
            for fd in (
                sync_read_fd,
                sync_write_fd,
                status_read_fd,
                status_write_fd,
                go_read_fd,
                go_write_fd,
            ):
                try:
                    os.close(fd)
                except OSError:
                    pass
            return _err(
                "pid_namespace_error",
                f"fork() into PID namespace failed: {exc}",
            )

        if child_pid == 0:
            os.close(sync_write_fd)
            os.close(status_read_fd)
            os.close(go_write_fd)
            self._run_pid_namespace_init_setup(
                libc=libc,
                sync_read_fd=sync_read_fd,
                status_write_fd=status_write_fd,
                go_read_fd=go_read_fd,
            )
            self.pid_namespace_entered = True
            return None

        os.close(sync_read_fd)
        os.close(status_write_fd)
        os.close(go_read_fd)
        try:
            _drop_all_capabilities(libc)
        except OSError:
            pass
        return self._supervise_pid_namespace_init(
            child_pid=child_pid,
            sync_write_fd=sync_write_fd,
            status_read_fd=status_read_fd,
            go_write_fd=go_write_fd,
        )

    def _run_pid_namespace_init_setup(
        self,
        *,
        libc: ctypes.CDLL,
        sync_read_fd: int,
        status_write_fd: int,
        go_read_fd: int,
    ) -> None:
        try:
            ctypes.set_errno(0)
            if libc.prctl(_PR_SET_PDEATHSIG, signal.SIGKILL, 0, 0, 0) != 0:
                err_num = ctypes.get_errno()
                raise OSError(
                    err_num,
                    f"prctl(PR_SET_PDEATHSIG) failed: {os.strerror(err_num)} (errno={err_num})",
                )
            sync_byte = _read_exact_fd(sync_read_fd, 1)
            os.close(sync_read_fd)
            sync_read_fd = -1
            if sync_byte != b"1":
                os.close(status_write_fd)
                os.close(go_read_fd)
                os._exit(1)

            current_pid = os.getpid()
            if current_pid != 1:
                raise RuntimeError(
                    f"expected PID 1 inside child PID namespace, got {current_pid}"
                )

            ctypes.set_errno(0)
            mount_flags = _MS_NOSUID | _MS_NODEV | _MS_NOEXEC
            if libc.mount(b"proc", b"/proc", b"proc", mount_flags, None) != 0:
                err_num = ctypes.get_errno()
                raise OSError(
                    err_num,
                    f"mount('proc', '/proc', 'proc') failed: {os.strerror(err_num)} (errno={err_num})",
                )
            _drop_all_capabilities(libc)

            _write_all_fd(
                status_write_fd,
                json.dumps(
                    {"ok": True, "pid": current_pid, "proc_mounted": True}
                ).encode("utf-8"),
            )
            os.close(status_write_fd)
            status_write_fd = -1

            go_byte = _read_exact_fd(go_read_fd, 1)
            os.close(go_read_fd)
            go_read_fd = -1
            if go_byte != b"1":
                os._exit(1)
        except BaseException as exc:
            if sync_read_fd >= 0:
                try:
                    os.close(sync_read_fd)
                except OSError:
                    pass
            if status_write_fd >= 0:
                try:
                    _write_all_fd(
                        status_write_fd,
                        json.dumps({"ok": False, "error": str(exc)}).encode("utf-8"),
                    )
                except OSError:
                    pass
                try:
                    os.close(status_write_fd)
                except OSError:
                    pass
            if go_read_fd >= 0:
                try:
                    os.close(go_read_fd)
                except OSError:
                    pass
            os._exit(1)

    def _supervise_pid_namespace_init(
        self,
        *,
        child_pid: int,
        sync_write_fd: int,
        status_read_fd: int,
        go_write_fd: int,
    ) -> dict[str, Any]:
        def _forward_kill(_signum: int, _frame: Any) -> None:
            try:
                os.kill(child_pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

        signal.signal(signal.SIGTERM, _forward_kill)

        try:
            _write_all_fd(sync_write_fd, b"1")
        except OSError:
            pass
        finally:
            os.close(sync_write_fd)

        raw_status = _read_all_fd(status_read_fd)
        os.close(status_read_fd)

        parsed_status: dict[str, Any] | None = None
        if raw_status:
            try:
                decoded = json.loads(raw_status.decode("utf-8"))
                if isinstance(decoded, dict):
                    parsed_status = decoded
            except (UnicodeDecodeError, ValueError):
                parsed_status = None

        if (
            parsed_status is None
            or parsed_status.get("ok") is not True
            or parsed_status.get("pid") != 1
            or parsed_status.get("proc_mounted") is not True
        ):
            try:
                os.close(go_write_fd)
            except OSError:
                pass
            try:
                os.kill(child_pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            _reap_child_pid(child_pid)
            self.closed = True
            detail = (
                str(parsed_status.get("error"))
                if parsed_status and parsed_status.get("error")
                else "PID namespace init failed before handshake"
            )
            return _err("pid_namespace_error", detail)

        self.send(
            _ok(
                pid=1,
                init_pid=child_pid,
                pid_namespace=True,
                proc_mounted=True,
            )
        )
        try:
            self.proto_in.close()
        except OSError:
            pass
        try:
            self.proto_out.close()
        except OSError:
            pass

        try:
            _write_all_fd(go_write_fd, b"1")
        except OSError:
            pass
        finally:
            os.close(go_write_fd)

        # Kernel zap_pid_ns_processes() reaps all namespace descendants before waitpid returns.
        wait_status = _reap_child_pid(child_pid)
        self._cleanup_files()
        if os.WIFEXITED(wait_status):
            exit_code = os.WEXITSTATUS(wait_status)
        elif os.WIFSIGNALED(wait_status):
            exit_code = 128 + os.WTERMSIG(wait_status)
        else:
            exit_code = 1
        os._exit(exit_code)

    def _handle_init_begin(self, msg: dict[str, Any]) -> dict[str, Any]:
        if self.role is not None:
            return _err("protocol_error", "init_begin already called")
        role = msg.get("role")
        if role not in _VALID_ROLES:
            return _err("protocol_error", f"invalid child role: {role!r}")
        raw_limit = msg.get("max_unpacked_bytes", HARD_MAX_UNPACKED_BYTES)
        if isinstance(raw_limit, bool) or not isinstance(raw_limit, int) or raw_limit < 1:
            return _err("protocol_error", "max_unpacked_bytes must be a positive int")
        entrypoints = msg.get("entrypoints")
        if not isinstance(entrypoints, dict):
            return _err("protocol_error", "entrypoints must be an object")
        contracts_source = msg.get("contracts_source")
        if not isinstance(contracts_source, str) or not contracts_source.strip():
            return _err("protocol_error", "contracts_source must be a non-empty string")
        try:
            self.contracts = _install_extensions_shim(contracts_source)
        except Exception as exc:
            return _err(
                "protocol_error",
                f"failed to load extension contracts: {type(exc).__name__}: {exc}",
                exception_type=type(exc).__name__,
            )
        self.role = role
        self.max_unpacked_bytes = min(raw_limit, HARD_MAX_UNPACKED_BYTES)
        self.entrypoints = dict(entrypoints)
        return _ok()

    def _handle_init_files(self, msg: dict[str, Any]) -> dict[str, Any]:
        if self.role is None or self.initialized:
            return _err("protocol_error", "init_files out of sequence")
        entries = msg.get("files")
        if not isinstance(entries, list):
            return _err("protocol_error", "files must be a list")
        for entry in entries:
            if not isinstance(entry, dict):
                return _err("protocol_error", "file entry must be an object")
            try:
                rel_path = _validate_relative_path(entry.get("path"))
            except ValueError as exc:
                return _err("invalid_path", str(exc))
            encoded = entry.get("content_b64")
            if not isinstance(encoded, str):
                return _err("protocol_error", f"content_b64 must be str for {rel_path!r}")
            try:
                data = base64.b64decode(encoded.encode("ascii"), validate=True)
            except (ValueError, UnicodeEncodeError) as exc:
                return _err("protocol_error", f"invalid base64 for {rel_path!r}: {exc}")

            if self.total_unpacked_bytes + len(data) > self.max_unpacked_bytes:
                self._cleanup_files()
                self.closed = True
                return _err(
                    "package_too_large",
                    f"unpacked package exceeds limit ({self.max_unpacked_bytes} bytes)",
                )

            target = (self.package_root / rel_path).resolve()
            if not target.is_relative_to(self.package_root):
                return _err("invalid_path", f"path escapes package root: {rel_path!r}")
            target.parent.mkdir(parents=True, exist_ok=True)
            mode = "ab" if bool(entry.get("append")) else "wb"
            with target.open(mode) as handle:
                handle.write(data)
            self.total_unpacked_bytes += len(data)
        return _ok()

    def _handle_init_finish(self) -> dict[str, Any]:
        if self.role is None or self.initialized:
            return _err("protocol_error", "init_finish out of sequence")

        wheel_paths: list[Path] = []
        wheel_uncompressed_total = 0
        for wheel_path in sorted(self.package_root.rglob("*.whl")):
            if not wheel_path.is_file():
                continue
            remaining = self.max_unpacked_bytes - (
                self.total_unpacked_bytes + wheel_uncompressed_total
            )
            try:
                wheel_uncompressed_total += _validate_wheel(
                    wheel_path, remaining_budget=max(0, remaining)
                )
            except OverflowError as exc:
                self._cleanup_files()
                return _err("package_too_large", str(exc))
            except ValueError as exc:
                return _err("invalid_wheel", str(exc))
            wheel_paths.append(wheel_path)

        search_paths: list[str] = []
        src_dir = self.package_root / "src"
        if src_dir.is_dir():
            search_paths.append(str(src_dir))
        search_paths.append(str(self.package_root))
        for wheel_path in wheel_paths:
            search_paths.append(str(wheel_path))
        for path_str in reversed(search_paths):
            if path_str not in sys.path:
                sys.path.insert(0, path_str)

        try:
            if self.role == _ROLE_WORLD:
                return self._init_world_role()
            if self.role == _ROLE_VERIFIER:
                return self._init_verifier_role()
            return self._init_reference_role()
        except _UNTRUSTED_ERRORS as exc:
            if sys.is_finalizing():
                raise
            return _err(
                "load_error",
                f"{type(exc).__name__}: {exc}",
                exception_type=type(exc).__name__,
            )

    def _init_world_role(self) -> dict[str, Any]:
        assert self.contracts is not None
        contracts = self.contracts
        world_spec = self.entrypoints.get("world")
        if not world_spec:
            return _err("load_error", "missing entrypoints.world")
        world_obj = _instantiate(_load_entrypoint(world_spec), contracts.World)
        self.world = world_obj

        discovered: list[tuple[Any, Callable[..., Any]]] = _collect_tools(
            world_obj, contracts.ToolSpec
        )
        for pack_spec in self.entrypoints.get("tools") or ():
            pack_obj = _instantiate(
                _load_entrypoint(pack_spec), contracts.ToolPack, world_obj
            )
            discovered.extend(_collect_tools(pack_obj, contracts.ToolSpec))

        for spec, bound_method in discovered:
            if spec.name in self.tool_specs:
                raise ValueError(f"duplicate tool name {spec.name!r}")
            self.tool_specs[spec.name] = spec
            self.tool_callables[spec.name] = bound_method
            self.tool_order.append(spec.name)
        self.active_tool_names = list(self.tool_order)

        events_spec = self.entrypoints.get("events")
        if events_spec:
            self.event_source = _instantiate(
                _load_entrypoint(events_spec), contracts.EventSource
            )

        persona_spec = self.entrypoints.get("persona")
        if persona_spec:
            loaded_persona = _load_entrypoint(persona_spec)
            if not callable(loaded_persona):
                raise TypeError("entrypoints.persona must be a Persona class or callable")
            self.persona_factory = loaded_persona

        self.initialized = True
        return _ok(
            tools=[
                self.tool_specs[name].model_dump(mode="json")
                for name in self.tool_order
            ]
        )

    def _init_verifier_role(self) -> dict[str, Any]:
        assert self.contracts is not None
        contracts = self.contracts
        verifier_spec = self.entrypoints.get("verifier")
        if verifier_spec:
            self.verifier = _instantiate(
                _load_entrypoint(verifier_spec), contracts.EvidenceVerifier
            )
        tasks_spec = self.entrypoints.get("tasks")
        if tasks_spec:
            self.task_source = _instantiate(
                _load_entrypoint(tasks_spec), contracts.TaskSource
            )
        self.initialized = True
        return _ok()

    def _init_reference_role(self) -> dict[str, Any]:
        assert self.contracts is not None
        reference_spec = self.entrypoints.get("reference")
        if not reference_spec:
            return _err("load_error", "missing entrypoints.reference")
        self.reference = _instantiate(
            _load_entrypoint(reference_spec), self.contracts.Reference
        )
        self.initialized = True
        return _ok()

    def _resolve_active_tools(self, task: Any) -> list[dict[str, Any]]:
        assert self.world is not None
        if task is None:
            names = list(self.tool_order)
        else:
            allowed = self.world.tools(task)
            if allowed is None:
                names = list(self.tool_order)
            else:
                if isinstance(allowed, (str, bytes)) or not isinstance(allowed, Sequence):
                    raise TypeError("World.tools(task) must return a sequence of tool names or None")
                names = []
                for item in allowed:
                    if not isinstance(item, str) or item not in self.tool_specs:
                        raise ValueError(f"World.tools(task) returned unknown tool {item!r}")
                    if item not in names:
                        names.append(item)
        return [self.tool_specs[name].model_dump(mode="json") for name in names]

    def _handle_world_op(self, op: str, msg: dict[str, Any]) -> dict[str, Any]:
        assert self.world is not None
        assert self.contracts is not None
        contracts = self.contracts
        if op == "list_tools":
            raw_task = msg.get("task")
            task = (
                None
                if raw_task is None
                else _decode_task(
                    raw_task, task_type=contracts.Task, strip_private=True
                )
            )
            return _ok(tools=self._resolve_active_tools(task))

        if op == "reset":
            task = _decode_task(
                msg.get("task"), task_type=contracts.Task, strip_private=True
            )
            seed = msg.get("seed", 0)
            if isinstance(seed, bool) or not isinstance(seed, int):
                return _err("protocol_error", "seed must be an integer")
            self._close_persona()
            self.world.reset(task, seed)
            if self.persona_factory is not None:
                self.persona = _instantiate(self.persona_factory, contracts.Persona)
            active_specs = self._resolve_active_tools(task)
            self.active_tool_names = [spec["name"] for spec in active_specs]
            return _ok(tools=active_specs)

        if op == "call_tool":
            name = msg.get("name")
            arguments = msg.get("arguments", {})
            if not isinstance(name, str) or name not in self.tool_callables:
                return _err("unknown_tool", f"unknown tool: {name!r}")
            if name not in self.active_tool_names:
                return _err(
                    "tool_not_allowed",
                    f"tool {name!r} is not enabled for the active task",
                )
            if not isinstance(arguments, dict) or not _is_plain_json(arguments):
                return _err("invalid_arguments", "tool arguments must be a JSON object")
            method = self.tool_callables[name]
            signature = inspect.signature(method)
            try:
                bound = signature.bind(**arguments)
            except TypeError as exc:
                return _err("invalid_arguments", f"invalid arguments for {name!r}: {exc}")
            bound.apply_defaults()
            result = method(*bound.args, **bound.kwargs)
            if not _is_plain_json(result):
                return _err(
                    "invalid_result",
                    f"tool {name!r} returned non-JSON value ({type(result).__name__})",
                )
            return _ok(result=result)

        if op == "state":
            state_value = self.world.state()
            if not _is_plain_json(state_value):
                return _err(
                    "invalid_state",
                    f"World.state() returned non-JSON value ({type(state_value).__name__})",
                )
            return _ok(state=state_value)

        if op == "events":
            if self.event_source is None:
                return _ok(events=[])
            task = _decode_task(
                msg.get("task"), task_type=contracts.Task, strip_private=True
            )
            seed = msg.get("seed", 0)
            if isinstance(seed, bool) or not isinstance(seed, int):
                return _err("protocol_error", "seed must be an integer")
            raw_events = self.event_source.events(task, seed)
            encoded_events: list[dict[str, Any]] = []
            for item in raw_events:
                if not isinstance(item, contracts.Event):
                    return _err(
                        "invalid_event",
                        f"EventSource returned {type(item).__name__} instead of Event",
                    )
                if isinstance(item.after_call, bool) or not isinstance(item.after_call, int):
                    return _err("invalid_event", "Event.after_call must be an int")
                if not isinstance(item.text, str):
                    return _err("invalid_event", "Event.text must be a str")
                if item.fault is not None and not isinstance(item.fault, str):
                    return _err("invalid_event", "Event.fault must be str or None")
                if item.tool is not None and not isinstance(item.tool, str):
                    return _err("invalid_event", "Event.tool must be str or None")
                encoded_events.append(
                    {
                        "after_call": item.after_call,
                        "text": item.text,
                        "fault": item.fault,
                        "tool": item.tool,
                    }
                )
            return _ok(events=encoded_events)

        if op == "persona_opening":
            if self.persona is None:
                if self.persona_factory is None:
                    return _err("no_persona", "package defines no Persona entrypoint")
                self.persona = _instantiate(self.persona_factory, contracts.Persona)
            text = self.persona.opening()
            if not isinstance(text, str):
                return _err("invalid_persona", "Persona.opening() must return str")
            return _ok(text=text)

        if op == "persona_reply":
            if self.persona is None:
                if self.persona_factory is None:
                    return _err("no_persona", "package defines no Persona entrypoint")
                self.persona = _instantiate(self.persona_factory, contracts.Persona)
            agent_text = msg.get("agent_text")
            if not isinstance(agent_text, str):
                return _err("protocol_error", "agent_text must be a string")
            text = self.persona.reply(agent_text)
            if not isinstance(text, str):
                return _err("invalid_persona", "Persona.reply() must return str")
            return _ok(text=text)

        return _err("unknown_op", f"unsupported world op: {op!r}")

    def _handle_verifier_op(self, op: str, msg: dict[str, Any]) -> dict[str, Any]:
        assert self.contracts is not None
        contracts = self.contracts
        if op == "splits":
            if self.task_source is None:
                return _err("missing_entrypoint", "package defines no TaskSource")
            raw_splits = self.task_source.splits()
            if not isinstance(raw_splits, Mapping):
                return _err("invalid_splits", "TaskSource.splits() must return a mapping")
            splits: dict[str, int] = {}
            for split_name, count in raw_splits.items():
                if split_name not in _VALID_SPLITS:
                    return _err("invalid_splits", f"unsupported split {split_name!r}")
                if isinstance(count, bool) or not isinstance(count, int) or count < 0:
                    return _err("invalid_splits", f"invalid count for split {split_name!r}")
                splits[split_name] = count
            return _ok(splits=splits)

        if op == "task":
            if self.task_source is None:
                return _err("missing_entrypoint", "package defines no TaskSource")
            split = msg.get("split")
            index = msg.get("index")
            if split not in _VALID_SPLITS:
                return _err("protocol_error", f"invalid split: {split!r}")
            if isinstance(index, bool) or not isinstance(index, int) or index < 0:
                return _err("protocol_error", "index must be a non-negative integer")
            task = self.task_source.task(split, index)
            return _ok(task=_encode_task(task, task_type=contracts.Task))

        if op == "verify":
            if self.verifier is None:
                return _err("missing_entrypoint", "package defines no EvidenceVerifier")
            finished_run = _decode_finished_run(msg.get("run"), contracts=contracts)
            raw_evidence = self.verifier.verify(finished_run)
            error_msg, encoded = _encode_evidence(
                raw_evidence, evidence_type=contracts.Evidence
            )
            if error_msg is not None or encoded is None:
                code = (
                    "verifier_returned_none"
                    if raw_evidence is None
                    else "invalid_evidence"
                )
                return _err(code, error_msg or "invalid evidence")
            return _ok(evidence=encoded)

        return _err("unknown_op", f"unsupported verifier op: {op!r}")

    def _handle_reference_op(self, op: str, msg: dict[str, Any]) -> dict[str, Any]:
        assert self.contracts is not None
        if op != "solve":
            return _err("unknown_op", f"unsupported reference op: {op!r}")
        if self.reference is None:
            return _err("missing_entrypoint", "package defines no Reference")
        task = _decode_task(
            msg.get("task"), task_type=self.contracts.Task, strip_private=False
        )

        def call_tool(tool_name: str, /, **kwargs: Any) -> Any:
            if not isinstance(tool_name, str) or not tool_name:
                raise ValueError("tool name must be a non-empty string")
            if not _is_plain_json(kwargs):
                raise ValueError("tool arguments must be plain JSON")
            self.send(
                {
                    "callback": "tool_call",
                    "name": tool_name,
                    "arguments": kwargs,
                }
            )
            reply = self.receive()
            if reply is None:
                raise EOFError("parent closed connection during reference tool call")
            if not reply.get("ok"):
                raise RuntimeError(str(reply.get("error") or "tool call failed"))
            return reply.get("result")

        self.reference.solve(task, call_tool)
        return _ok()

    def _handle_close(self) -> dict[str, Any]:
        self._close_persona()
        if self.world is not None:
            try:
                self.world.close()
            except _UNTRUSTED_ERRORS:
                pass
            self.world = None
        self._cleanup_files()
        self.closed = True
        return _ok()

    def dispatch(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        op = msg.get("op")
        if not isinstance(op, str):
            return _err("protocol_error", "missing string op")
        if op == "close":
            return self._handle_close()
        if op == "enter_pid_namespace":
            return self._handle_enter_pid_namespace()
        if op == "init_begin":
            return self._handle_init_begin(msg)
        if op == "init_files":
            return self._handle_init_files(msg)
        if op == "init_finish":
            return self._handle_init_finish()
        if not self.initialized:
            return _err("protocol_error", f"op {op!r} before init_finish")
        try:
            if self.role == _ROLE_WORLD:
                return self._handle_world_op(op, msg)
            if self.role == _ROLE_VERIFIER:
                return self._handle_verifier_op(op, msg)
            return self._handle_reference_op(op, msg)
        except _UNTRUSTED_ERRORS as exc:
            if sys.is_finalizing():
                raise
            code = "verifier_raised" if self.role == _ROLE_VERIFIER else "package_error"
            return _err(
                code,
                f"{type(exc).__name__}: {exc}",
                exception_type=type(exc).__name__,
            )

    def run(self) -> None:
        self.send({"ready": True, "pid": os.getpid()})
        try:
            while not self.closed:
                msg = self.receive()
                if msg is None:
                    break
                reply = self.dispatch(msg)
                if reply is not None:
                    self.send(reply)
        finally:
            self._close_persona()
            if self.world is not None:
                try:
                    self.world.close()
                except _UNTRUSTED_ERRORS:
                    pass
                self.world = None
            self._cleanup_files()
            if self.pid_namespace_entered:
                try:
                    self.proto_out.flush()
                except OSError:
                    pass
                try:
                    sys.stderr.flush()
                except OSError:
                    pass
                os._exit(0)


def main() -> None:
    proto_in_fd = os.dup(0)
    proto_out_fd = os.dup(1)
    devnull_fd = os.open(os.devnull, os.O_RDONLY)
    try:
        os.dup2(devnull_fd, 0)
    finally:
        os.close(devnull_fd)
    os.dup2(2, 1)

    proto_in = os.fdopen(proto_in_fd, "r", encoding="utf-8")
    proto_out = os.fdopen(proto_out_fd, "w", encoding="utf-8", buffering=1)
    sys.stdin = open(os.devnull, "r", encoding="utf-8")
    sys.stdout = sys.stderr

    package_root = Path(tempfile.mkdtemp(prefix="alk_pkg_", dir="/tmp"))
    session = _ChildSession(
        package_root=package_root,
        proto_in=proto_in,
        proto_out=proto_out,
    )
    session.run()


if __name__ == "__main__":
    main()
