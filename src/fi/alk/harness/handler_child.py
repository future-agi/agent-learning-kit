"""Generated tool handlers in a process of their own: the agent's interpreter, as the agent ran.

A bound handler imports the agent's own code (`GeneratedWorld.reach`). That code needs what the agent's process had: its
interpreter and packages (the bundle's agent venv, not the harness's), its environment and the secrets it was started
with. Under per-user isolation it must also not run as the harness, which can read held-back cases. So a conversation's
or an episode's handlers run in one handler child: under per-user isolation always, as a declared user, and wherever the
caller names the agent's process (`AgentProcess`), with that process's interpreter, environment and directory.

The child is `world/handler_child.py`, which needs nothing beyond the standard library and the agent's own packages. It
gets the agent's import paths on stdin and runs each handler's `handle(args, db)` as the world asks over a socketpair;
`db` reaches the world's store through this side, so the child holds no database address and imports nothing of the
harness. Whether an outcome is a refusal or a crash, and recording it, stay with the world on this side (`ChildWorld`).
"""

from __future__ import annotations

import atexit
import contextlib
import contextvars
import json
import logging
import os
import selectors
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import weakref
from collections.abc import Iterator
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from . import containment
from .bundle_v2 import ProcessUser
from .hosted_scheduler import CallAborted
from .privilege import IsolationMode, isolation_mode
from .process_runtime import (
    AgentProcess,
    ProcessRuntimeError,
    _as_declared_user,
    default_user_resolver,
    world_process_username,
    world_scratch_dir,
)
from .world.handler_child import decode, encode
from .world.handler_host import _CHILD, HandlerHostError, _answer, _rebuild
from .world.runtime import Db, GeneratedWorld, ToolError, import_paths

logger = logging.getLogger(__name__)

# The declared user a handler child runs as under per-user isolation: the agent's own, since the agent's code is what it
# runs.
HANDLER_USER = ProcessUser.SVC_AGENT
MAX_MESSAGE_BYTES = 4 * 1024 * 1024
CALL_TIMEOUT_SECONDS = 300.0
INIT_WRITE_TIMEOUT_SECONDS = 30.0


def _write_init(fd: int, payload: bytes) -> None:
    deadline = time.monotonic() + INIT_WRITE_TIMEOUT_SECONDS
    os.set_blocking(fd, False)
    pending = memoryview(payload)
    with selectors.PollSelector() as selector:
        selector.register(fd, selectors.EVENT_WRITE)
        while pending:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not selector.select(remaining):
                raise TimeoutError("handler child initialization write timed out")
            try:
                written = os.write(fd, pending)
            except BlockingIOError:
                continue
            pending = pending[written:]


class HandlerChannel:
    """The world's end of a handler child's socket: one handler run there, its database requests answered here."""

    def __init__(
        self,
        sock: socket.socket,
        *,
        process: subprocess.Popen | None = None,
        timeout: float = CALL_TIMEOUT_SECONDS,
    ) -> None:
        self._sock = sock
        self._process = process
        self._timeout = timeout
        self._sock.settimeout(timeout)
        # Read straight off the socket, never through a file object of its own: one would keep the descriptor open
        # after whoever owns the socket closes it.
        self._pending = bytearray()
        # Once a reply is lost or garbled the two ends no longer agree on what comes next.
        self._broken = ""

    def run(self, source: str, name: str, arguments: dict[str, Any], db: Db) -> Any:
        """`handle(arguments, db)` of `source`, run in the child: its value, or what it raised (`handler_host._rebuild`).
        `db.session` and `db.state` come back as the handler left them."""
        encoded_args = encode(arguments)
        if len(_line({"args": encoded_args})) > MAX_MESSAGE_BYTES:
            # Arguments that large are the agent's own doing; the world did not fail.
            raise ToolError("tool arguments exceed the handler message limit", category="invalid_input")
        payload: dict[str, Any] = {
            "source": source,
            "name": name,
            "args": encoded_args,
            "session": encode(db.session),
        }
        if db.state is not None:
            payload["state"] = encode(db.state)
        request = _line({"call": payload})
        if len(request) > MAX_MESSAGE_BYTES:
            # Adopted state or the handler envelope exceeded the limit — never a tool refusal.
            raise CallAborted(
                "handler_message_limit: world state or handler exceeds the handler message limit",
                code="call_failed",
            )
        if self._broken:
            raise CallAborted(self._broken, code="call_failed")
        deadline = time.monotonic() + self._timeout
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(self._sock, selectors.EVENT_READ)
                self._send_all(request, deadline, selector)
                while "db" in (message := self._receive(deadline, selector)):
                    self._send_all(_line(_answer(db, message["db"])), deadline, selector)
            if "session" in message:
                db.session.clear()
                db.session.update(decode(message["session"]))
            if "state" in message:
                db.state = decode(message["state"])
            if "result" in message:
                return decode(message["result"])
            raised = _rebuild(message["raised"])
        except (OSError, EOFError, ValueError, TypeError, KeyError, AttributeError, RecursionError) as exc:
            # The handlers' process is gone or misbehaving: the world fell over, not the agent.
            self._broken = f"handler_child_failed: {type(exc).__name__}"
            raise CallAborted(self._broken, code="call_failed") from exc
        raise raised

    def _send_all(
        self, data: bytes, deadline: float, selector: selectors.BaseSelector
    ) -> None:
        pending = memoryview(data)
        if not pending:
            return
        selector.modify(self._sock, selectors.EVENT_WRITE)
        while pending:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("handler child call timed out")
            wait = min(remaining, 0.25) if self._process is not None else remaining
            ready = selector.select(wait)
            if not ready:
                if self._process is not None and self._process.poll() is not None:
                    raise BrokenPipeError("the handler child exited")
                continue
            self._sock.settimeout(max(0.001, deadline - time.monotonic()))
            written = self._sock.send(pending)
            if written <= 0:
                raise BrokenPipeError("the handler child closed its socket")
            pending = pending[written:]

    def _receive(
        self, deadline: float, selector: selectors.BaseSelector
    ) -> dict[str, Any]:
        searched = 0
        selector.modify(self._sock, selectors.EVENT_READ)
        while (end := self._pending.find(b"\n", searched)) < 0:
            if len(self._pending) > MAX_MESSAGE_BYTES:
                raise ValueError("the handler child sent an oversized message")
            searched = len(self._pending)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("handler child call timed out")
            wait = min(remaining, 0.25) if self._process is not None else remaining
            ready = selector.select(wait)
            if not ready:
                if self._process is not None and self._process.poll() is not None:
                    # Drain any reply buffered right before exit before failing as EOF.
                    if selector.select(0):
                        chunk = self._sock.recv(65536)
                        if chunk:
                            self._pending += chunk
                            continue
                    raise EOFError("the handler child exited")
                continue
            self._sock.settimeout(max(0.001, deadline - time.monotonic()))
            chunk = self._sock.recv(65536)
            if not chunk:
                raise EOFError("the handler child closed its socket")
            self._pending += chunk
        if end > MAX_MESSAGE_BYTES:
            raise ValueError("the handler child sent an oversized message")
        line = bytes(self._pending[:end])
        del self._pending[: end + 1]
        message = json.loads(line)
        if not isinstance(message, dict) or not ({"db", "result", "raised"} & message.keys()):
            raise ValueError("the handler child sent a malformed message")
        return message

    def close(self) -> None:
        self._sock.close()


def _line(message: dict[str, Any]) -> bytes:
    return (json.dumps(message) + "\n").encode("utf-8")


class ChildWorld(GeneratedWorld):
    """A world whose handlers run in the handler child.

    Nothing of the agent's code is imported here: `reach` is never called. State is read through this side's own store
    connection, as the harness; what the agent's code asks of `db` is answered on `handler_store`, the agent's tools'
    own role where the world has one. Each outcome is classified and recorded here, as for any world.
    """

    # The child failing (gone, timed out, out of step) is ours, never the agent's tool answering: it escapes the call.
    harness_faults = (CallAborted,)

    def __init__(
        self,
        *,
        store: Any,
        channel: HandlerChannel,
        tools: list[dict[str, Any]],
        handlers: dict[str, str],
        refusal_signature: str,
        handler_store: Any = None,
    ) -> None:
        super().__init__(store=store)
        self._channel = channel
        self._handler_store = store if handler_store is None else handler_store
        self.tools = [dict(tool) for tool in tools]
        self.handlers = dict(handlers)
        self.refusal_signature = refusal_signature

    def reach(self, source_root: str, subfolder: str = "") -> None:
        raise RuntimeError("a handler child's world never imports the agent's code here")

    def _handle(self, name: str, args: dict[str, Any], db: Db) -> Any:
        return self._channel.run(self.handlers[name], name, args, replace(db, store=self._handler_store))


@dataclass
class HandlerChild:
    """A started handler child and the end of its socket for whoever runs the conversation."""

    process: subprocess.Popen
    sock: socket.socket
    # The child's cgroup leaf under per-user isolation: what the agent's code starts dies with it.
    leaf: containment.Leaf | None = None

    def close(self) -> None:
        try:
            self.sock.close()
        finally:
            try:
                _stop(self.process)
            finally:
                if self.leaf is not None:
                    try:
                        self.leaf.close()
                    finally:
                        if getattr(self.process, "returncode", None) is None and callable(
                            getattr(self.process, "wait", None)
                        ):
                            try:
                                self.process.wait(timeout=5)
                            except subprocess.TimeoutExpired:
                                logger.warning(
                                    "handler child pid=%s did not exit within 5s after leaf teardown",
                                    getattr(self.process, "pid", None),
                                )


def _stop(process: subprocess.Popen) -> None:
    # Always signal the child's process group even if the leader already exited: a forked
    # grandchild in the same session stays alive under PGID == process.pid until killed.
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except PermissionError as exc:
        # On macOS, killpg raises EPERM while the session leader is exiting (P_WEXIT) or zombie.
        if getattr(process, "returncode", None) is None and process.poll() is None:
            try:
                process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                raise exc from None
            # Leader just finished exiting; signal the group once more in case grandchildren remain.
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
    if getattr(process, "returncode", None) is not None:
        return
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        logger.warning(
            "handler child pid=%s did not exit within 5s after SIGKILL",
            getattr(process, "pid", None),
        )


def _open_source_to(source: Path, gid: int) -> None:
    """The child imports the agent's code from the upload, which the harness keeps to itself.

    Its group reads it, and nobody else; the harness keeps ownership. Opened once per job: a
    root already in the group was opened whole by an earlier conversation.
    """
    if source.stat().st_gid == gid:
        return
    for path in (*source.rglob("*"), source):
        if path.is_symlink():
            continue
        os.chown(path, -1, gid, follow_symlinks=False)
        path.chmod(path.stat().st_mode | (0o050 if path.is_dir() else 0o040))


def _python(environment: dict[str, str]) -> str:
    """The interpreter the agent's process finds first: its venv's, which the provider puts first on its `PATH`."""
    path = environment.get("PATH")
    return shutil.which("python3", path=path) or shutil.which("python", path=path) or sys.executable


def start_handler_child(
    *,
    source: Path | None,
    work_directory: Path,
    world_index: int,
    subfolder: str = "",
    agent: AgentProcess | None = None,
) -> HandlerChild:
    """Start the child for one conversation or episode: as the agent's process ran when `agent` names it, else with the
    harness's interpreter and nothing of its environment. Under per-user isolation a handler user that does not resolve
    is refused."""
    resolved = None
    source_group_gid: int | None = None
    if isolation_mode() is IsolationMode.PER_USER:
        base_user = default_user_resolver(HANDLER_USER.value)
        if base_user is None:
            # The image guarantees the base user; without it pooled worlds have no shared
            # supplementary group for reading the source tree.
            raise CallAborted(
                f"handler_user_unavailable: {HANDLER_USER.value} does not resolve in this sandbox",
                code="call_failed",
            )
        resolved = (
            default_user_resolver(world_process_username(HANDLER_USER, world_index))
            or base_user
        )
        source_group_gid = base_user.pw_gid
    # No bundle process can be named `_handlers`, so this never meets a process's own directory.
    scratch = world_scratch_dir(work_directory, world_index, "_handlers")
    scratch.mkdir(parents=True, exist_ok=True)
    if resolved is not None:
        os.chown(scratch, resolved.pw_uid, resolved.pw_gid)
        scratch.chmod(0o700)
        if source is not None and source_group_gid is not None:
            _open_source_to(source, source_group_gid)
    # What the agent's code prints stays out of the harness's own log. The file sits beside the
    # scratch directory, where only the harness writes: inside it the agent could plant a link.
    log = os.open(
        scratch.parent / "_handlers.log",
        os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_CLOEXEC,
        0o600,
    )
    try:
        parent_end, child_end = socket.socketpair()
    except BaseException:
        os.close(log)
        raise
    if agent is not None:
        # The agent's own environment, its secrets among them: its code reads them as it does in its process.
        environment, python, directory = dict(agent.environment), _python(dict(agent.environment)), agent.cwd
    else:
        environment = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(scratch),
            "TMPDIR": str(scratch),
            "LANG": "C.UTF-8",
        }
        python, directory = sys.executable, scratch
    try:
        # `-I`: no `PYTHONPATH` (the agent's own start-up hooks stay in its process) and no user site; the venv's
        # packages stay.
        process, leaf = containment.popen(
            [python, "-I", "-c", _CHILD, str(child_end.fileno())],
            stdin=subprocess.PIPE,
            stdout=log,
            stderr=log,
            env=environment,
            cwd=directory,
            pass_fds=(child_end.fileno(),),
            start_new_session=True,
            **(
                _as_declared_user({"user": resolved.pw_uid, "group": resolved.pw_gid})
                if resolved is not None
                else {}
            ),
        )
    except BaseException:
        parent_end.close()
        raise
    finally:
        child_end.close()
        os.close(log)
    try:
        assert process.stdin is not None
        with process.stdin:
            # An agent built from a folder imports its own modules by flat name, as it does in-process.
            paths = import_paths(str(source), subfolder) if source is not None else []
            init = {"import_paths": paths, "most_bytes": MAX_MESSAGE_BYTES}
            _write_init(process.stdin.fileno(), json.dumps(init).encode("utf-8"))
    except BaseException:
        HandlerChild(process, parent_end, leaf).close()
        raise
    return HandlerChild(process, parent_end, leaf)


class HandlerChildError(HandlerHostError):
    """The handler child failed or exited during a builder/authoring call, never a tool refusal."""


_SOURCE_ISOLATION: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "alk_source_isolation", default=False
)

_STATE_LOADER_HANDLER = (
    "def handle(args, db):\n"
    "    module = str(args['module'])\n"
    "    called = str(args['callable'])\n"
    "    loaded = __import__(module, fromlist=[called])\n"
    "    factory = getattr(loaded, called)\n"
    "    value = factory()\n"
    "    try:\n"
    "        frozen = json.dumps(value, allow_nan=False)\n"
    "    except (TypeError, ValueError) as exc:\n"
    "        raise ValueError(\n"
    "            f'adopted state must be plain JSON (got {type(value).__name__}): {exc}'\n"
    "        ) from None\n"
    "    stack = [value]\n"
    "    while stack:\n"
    "        node = stack.pop()\n"
    "        kind = type(node)\n"
    "        if kind in (type(None), bool, int, float, str):\n"
    "            continue\n"
    "        if kind is list:\n"
    "            stack.extend(node)\n"
    "            continue\n"
    "        if kind is dict:\n"
    "            for k, v in node.items():\n"
    "                if type(k) is not str:\n"
    "                    raise ValueError(\n"
    "                        'adopted state does not survive a plain JSON round-trip '\n"
    "                        '(for example sets, tuples, non-string dict keys, or custom objects)'\n"
    "                    )\n"
    "                stack.append(v)\n"
    "            continue\n"
    "        raise ValueError(\n"
    "            'adopted state does not survive a plain JSON round-trip '\n"
    "            '(for example sets, tuples, non-string dict keys, or custom objects)'\n"
    "        )\n"
    "    return json.loads(frozen)\n"
)


def source_isolation_active() -> bool:
    """Whether customer modules must run in the handler child instead of in-process."""
    return _SOURCE_ISOLATION.get() or isolation_mode() is IsolationMode.PER_USER


@contextlib.contextmanager
def source_isolation_scope(enabled: bool = True) -> Iterator[None]:
    """Force customer module imports and handler calls in this context into the handler child."""
    token = _SOURCE_ISOLATION.set(enabled)
    try:
        yield
    finally:
        _SOURCE_ISOLATION.reset(token)


class _SessionResources:
    """Mutable resource holder kept separate from `HandlerSession` so `weakref.finalize` can clean it up."""

    def __init__(self) -> None:
        self.child: HandlerChild | None = None
        self.channel: HandlerChannel | None = None
        self.started_for: tuple[str, str] | None = None
        self.work_dir: Path | None = None

    def stop_child(self) -> None:
        child = self.child
        self.child = None
        self.channel = None
        self.started_for = None
        if child is not None:
            child.close()

    def close(self) -> None:
        try:
            self.stop_child()
        finally:
            work_dir = self.work_dir
            self.work_dir = None
            if work_dir is not None:
                try:
                    shutil.rmtree(work_dir)
                except FileNotFoundError:
                    pass
                except OSError as exc:
                    logger.warning("failed to remove handler scratch %s: %s", work_dir, exc)


_LIVE_SESSIONS: weakref.WeakSet[HandlerSession] = weakref.WeakSet()


@atexit.register
def _close_live_sessions() -> None:
    for session in list(_LIVE_SESSIONS):
        try:
            session.close()
        except Exception:  # noqa: BLE001 - best-effort shutdown cleanup across remaining sessions
            logger.warning("failed to close handler session during shutdown", exc_info=True)


class HandlerSession:
    """Lazy, restartable handler child for builder and authoring worlds.

    Keeps customer modules out of the service process's `sys.path` and `sys.modules`:
    `start_handler_child` runs on first execution, reuses the live child across calls for the
    same `(source_root, subfolder)`, and restarts cleanly if a customer module crashes it.
    """

    def __init__(
        self,
        source_root: str = "",
        subfolder: str = "",
        *,
        timeout: float = CALL_TIMEOUT_SECONDS,
    ) -> None:
        self._source_root = str(source_root or "")
        self._subfolder = str(subfolder or "")
        self._timeout = timeout
        self._lock = threading.RLock()
        self._resources = _SessionResources()
        self._finalizer = weakref.finalize(self, self._resources.close)
        _LIVE_SESSIONS.add(self)

    def configure(self, source_root: str, subfolder: str = "") -> None:
        with self._lock:
            new_root = str(source_root or "")
            new_sub = str(subfolder or "")
            if (new_root, new_sub) != (self._source_root, self._subfolder):
                self._source_root = new_root
                self._subfolder = new_sub
                if self._resources.started_for is not None:
                    self._resources.stop_child()

    def _ensure_work_dir(self) -> Path:
        work_dir = self._resources.work_dir
        if work_dir is None or not work_dir.is_dir():
            base = "/tmp" if isolation_mode() is IsolationMode.PER_USER and Path("/tmp").is_dir() else None
            work_dir = Path(tempfile.mkdtemp(prefix="alk-handler-", dir=base))
            self._resources.work_dir = work_dir
        if isolation_mode() is IsolationMode.PER_USER:
            # Traverse-only ancestors so svc-agent reaches worlds/w0/_handlers while _handlers.log stays private.
            work_dir.chmod(0o711)
            worlds_dir = work_dir / "worlds"
            world_dir = worlds_dir / "w0"
            world_dir.mkdir(parents=True, exist_ok=True)
            worlds_dir.chmod(0o711)
            world_dir.chmod(0o711)
        return work_dir

    def _ensure_channel(self) -> HandlerChannel:
        target = (self._source_root, self._subfolder)
        if (
            self._resources.channel is not None
            and self._resources.started_for == target
            and not self._resources.channel._broken
        ):
            child = self._resources.child
            poll = getattr(child.process, "poll", None) if child is not None else None
            if not callable(poll) or poll() is None:
                return self._resources.channel
        self._resources.stop_child()
        try:
            work_dir = self._ensure_work_dir()
            candidate = Path(self._source_root) if self._source_root else None
            source = candidate if candidate is not None and candidate.is_dir() else None
            child = start_handler_child(
                source=source,
                work_directory=work_dir,
                world_index=0,
                subfolder=self._subfolder,
            )
        except (CallAborted, OSError, TimeoutError, ProcessRuntimeError) as exc:
            raise HandlerChildError(str(exc)) from exc
        try:
            channel = HandlerChannel(child.sock, process=child.process, timeout=self._timeout)
        except OSError as exc:
            child.close()
            raise HandlerChildError(str(exc)) from exc
        except BaseException:
            child.close()
            raise
        self._resources.child = child
        self._resources.channel = channel
        self._resources.started_for = target
        return channel

    def run(self, source: str, name: str, arguments: dict[str, Any], db: Db) -> Any:
        with self._lock:
            channel = self._ensure_channel()
            try:
                return channel.run(source, name, arguments, db)
            except CallAborted as exc:
                if channel._broken:
                    self._resources.stop_child()
                raise HandlerChildError(str(exc)) from exc

    def load_state(self, module: str, called: str) -> Any:
        return self.run(
            _STATE_LOADER_HANDLER,
            "adopt_state",
            {"module": module, "callable": called},
            Db(store=None),
        )

    def close(self) -> None:
        with self._lock:
            self._resources.close()
            self._finalizer.detach()
