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

import json
import os
import re
import selectors
import shutil
import signal
import socket
import subprocess
import sys
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from . import containment
from .bundle_v2 import ProcessUser
from .hosted_scheduler import CallAborted
from .privilege import IsolationMode, isolation_mode
from .process_runtime import (
    AgentProcess,
    _as_declared_user,
    default_user_resolver,
    world_scratch_dir,
)
from .world.handler_child import decode, encode
from .world.handler_host import _CHILD, _answer, _rebuild
from .world.runtime import Db, GeneratedWorld, ToolError, import_paths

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

    def __init__(self, sock: socket.socket) -> None:
        self._sock = sock
        self._sock.settimeout(CALL_TIMEOUT_SECONDS)
        # Read straight off the socket, never through a file object of its own: one would keep the descriptor open
        # after whoever owns the socket closes it.
        self._pending = bytearray()
        # Once a reply is lost or garbled the two ends no longer agree on what comes next.
        self._broken = ""

    def run(self, source: str, name: str, arguments: dict[str, Any], db: Db) -> Any:
        """`handle(arguments, db)` of `source`, run in the child: its value, or what it raised (`handler_host._rebuild`).
        `db.session` comes back as the handler left it."""
        request = _line({"call": {"source": source, "name": name, "args": encode(arguments), "session": encode(db.session)}})
        if len(request) > MAX_MESSAGE_BYTES:
            # Arguments that large are the agent's own doing; the world did not fail.
            raise ToolError("tool arguments exceed the handler message limit", category="invalid_input")
        if self._broken:
            raise CallAborted(self._broken, code="call_failed")
        try:
            self._sock.sendall(request)
            while "db" in (message := self._receive()):
                self._sock.sendall(_line(_answer(db, message["db"])))
            if "session" in message:
                db.session.clear()
                db.session.update(decode(message["session"]))
            if "result" in message:
                return decode(message["result"])
            raised = _rebuild(message["raised"])
        except (OSError, EOFError, ValueError, TypeError, KeyError, AttributeError, RecursionError) as exc:
            # The handlers' process is gone or misbehaving: the world fell over, not the agent.
            self._broken = f"handler_child_failed: {type(exc).__name__}"
            raise CallAborted(self._broken, code="call_failed") from exc
        raise raised

    def _receive(self) -> dict[str, Any]:
        searched = 0
        while (end := self._pending.find(b"\n", searched)) < 0:
            if len(self._pending) > MAX_MESSAGE_BYTES:
                raise ValueError("the handler child sent an oversized message")
            searched = len(self._pending)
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
    # What the child reported of its interpreter (`executable`, `prefix`), when started as an agent's process ran.
    started: dict[str, Any] | None = None

    def close(self) -> None:
        try:
            self.sock.close()
        finally:
            _stop(self.process)
            if self.leaf is not None:
                self.leaf.close()


def _stop(process: subprocess.Popen) -> None:
    # The handlers keep nothing worth a graceful exit, and a child that ignored SIGTERM would
    # hold up the conversation's event loop.
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass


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


@dataclass(frozen=True)
class Interpreter:
    """The interpreter a handler child runs on, the `sys.prefix` it must report (None where it cannot be told from
    outside), and where it was taken from."""

    python: str
    prefix: str | None
    source: str


_PYTHON_NAME = re.compile(r"^python(?:\d+(?:\.\d+)*)?$")


def _is_file(path: Path) -> bool:
    try:
        return path.is_file()
    except OSError:
        return False


def _prefix_of(python: str) -> str | None:
    """The `sys.prefix` `python` runs with when it is a venv's (its `pyvenv.cfg` one up), else None."""
    venv = Path(python).parent.parent
    return str(venv) if _is_file(venv / "pyvenv.cfg") else None


def _at(python: str, source: str) -> Interpreter:
    return Interpreter(python, _prefix_of(python), source)


def _resolve(word: str, directory: Path | None, search_path: str | None) -> str | None:
    """`word` as `execvp` finds it: a path (relative to `directory`), else on `search_path`."""
    if "/" in word:
        path = Path(word) if Path(word).is_absolute() or directory is None else Path(directory) / word
        return str(path) if _is_file(path) else None
    return shutil.which(word, path=search_path)


def _proc(pid: int, name: str) -> bytes | None:
    try:
        return Path(f"/proc/{pid}/{name}").read_bytes()
    except OSError:
        return None


def _children(pid: int) -> list[int]:
    found = _proc(pid, f"task/{pid}/children") or b""
    return [int(one) for one in found.split() if one.isdigit()]


# How far below the agent's process a Python that runs its code is looked for: a launcher (`uv run`, `hatch run`,
# `pdm run`, a shell) and what it starts.
_MOST_DEPTH = 4


def _argv(pid: int) -> tuple[str, ...]:
    found = _proc(pid, "cmdline") or b""
    return tuple(one.decode(errors="replace") for one in found.split(b"\0")[:-1]) if found else ()


def _still_ours(pid: int, command: tuple[str, ...]) -> bool:
    """`pid` is still the process the agent was started as: its argv ends with the command it was started with (a
    wrapper that stays its parent may stand before it). A pid the system gave to another process since fails, and so
    does a start with no command to compare."""
    argv = _argv(pid)
    return bool(command) and len(argv) >= len(command) and argv[len(argv) - len(command) :] == command


def _descendants(pid: int) -> list[tuple[int, int]]:
    """`pid` and every process below it, to `_MOST_DEPTH`, each with its depth."""
    found, level = [(pid, 0)], [pid]
    for depth in range(1, _MOST_DEPTH + 1):
        level = [child for one in level for child in _children(one)]
        found += [(one, depth) for one in level]
    return found


def _running(pid: int, command: tuple[str, ...], search_path: str | None) -> Interpreter | None:
    """The Python that runs the agent's code, read off the running agent process (`pid`, checked to still be it) and
    the processes below it.

    1. The deepest Python process whose environment names a venv (`VIRTUAL_ENV`, which `uv run`, `hatch run`, `pdm run`
       and an activated venv set) that has `bin/python`: that venv.
    2. Else the deepest Python process: its argv's first word as `execvp` found it.
    A launcher above that process is never chosen over it, whether or not it names a venv itself: a launcher is
    itself a Python often enough (hatch, pdm), but what it starts is what imports the agent's code, and a launcher
    sets `VIRTUAL_ENV` for that child, not for itself. Never `/proc/<pid>/exe` while a path is known: that is a venv's
    link resolved, the base interpreter without the venv's packages."""
    if not _still_ours(pid, command):
        return None
    pythons: list[tuple[int, int, str, dict[str, str]]] = []
    for one, depth in _descendants(pid):
        try:
            executable = os.readlink(f"/proc/{one}/exe")
        except OSError:
            continue
        if not _PYTHON_NAME.match(Path(executable).name):
            continue
        environ = dict(
            entry.split("=", 1) for entry in (_proc(one, "environ") or b"").decode(errors="replace").split("\0") if "=" in entry
        )
        pythons.append((depth, one, executable, environ))
    deepest_first = sorted(pythons, key=lambda found: -found[0])
    for _, _, _, environ in deepest_first:
        venv = environ.get("VIRTUAL_ENV", "")
        if venv and _is_file(Path(venv) / "bin" / "python"):
            return Interpreter(str(Path(venv) / "bin" / "python"), venv, "agent process")
    for _, one, executable, environ in deepest_first:
        argv = _argv(one)
        try:
            cwd: Path | None = Path(os.readlink(f"/proc/{one}/cwd"))
        except OSError:
            cwd = None
        found = _resolve(argv[0], cwd, environ.get("PATH") or search_path) if argv and argv[0] else None
        return _at(found or executable, "agent process")
    return None


def _interpreter(agent: AgentProcess) -> Interpreter:
    """The agent's own interpreter, in this order: (a) the running agent process's (`_running`), when its pid is still
    that process; (b) its run command's first word, when that names a Python; (c) the `.venv` in its directory; (d) the
    first Python on its `PATH`."""
    search_path = dict(agent.environment).get("PATH")
    if agent.pid is not None:
        running = _running(agent.pid, tuple(agent.command), search_path)
        if running is not None:
            return running
    if agent.command and _PYTHON_NAME.match(Path(agent.command[0]).name):
        found = _resolve(agent.command[0], agent.cwd, search_path)
        if found:
            return _at(found, "run command")
    venv = Path(agent.cwd) / ".venv"
    if _is_file(venv / "bin" / "python"):
        return Interpreter(str(venv / "bin" / "python"), str(venv), "directory venv")
    found = shutil.which("python3", path=search_path) or shutil.which("python", path=search_path)
    return _at(found, "PATH") if found else Interpreter(sys.executable, None, "harness")


def _read_started(sock: socket.socket) -> dict[str, Any]:
    """The child's first line, what it reports of its interpreter. It sends nothing else until asked."""
    sock.settimeout(INIT_WRITE_TIMEOUT_SECONDS)
    pending = b""
    try:
        while not pending.endswith(b"\n"):
            chunk = sock.recv(1)
            if not chunk:
                raise EOFError("the handler child exited before it started")
            pending += chunk
            if len(pending) > 64 * 1024:
                raise ValueError("the handler child sent an oversized start report")
    finally:
        sock.settimeout(None)
    message = json.loads(pending)
    started = message.get("started") if isinstance(message, dict) else None
    if not isinstance(started, dict):
        raise ValueError("the handler child sent no start report")
    return started


def _same_path(one: str, other: str) -> bool:
    try:
        return one == other or os.path.realpath(one) == os.path.realpath(other)
    except OSError:
        return one == other


def _wrong_interpreter(started: dict[str, Any], chosen: Interpreter) -> str:
    """Why the child is not running the interpreter chosen for it (`_interpreter`), or "" when it is: the same
    `sys.prefix` where the choice says which, else the same executable."""
    prefix, executable = str(started.get("prefix") or ""), str(started.get("executable") or "")
    if chosen.prefix is not None and _same_path(prefix, chosen.prefix):
        return ""
    if chosen.prefix is None and _same_path(executable, chosen.python):
        return ""
    return (
        f"handler_child_wrong_interpreter: the child ran {executable!r} (prefix {prefix!r}), not the agent's "
        f"{chosen.python!r} (prefix {chosen.prefix!r}, from the {chosen.source})"
    )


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
    if isolation_mode() is IsolationMode.PER_USER:
        resolved = default_user_resolver(HANDLER_USER.value)
        if resolved is None:
            # The image guarantees the user; without it there is no safe place to run handlers.
            raise CallAborted(
                f"handler_user_unavailable: {HANDLER_USER.value} does not resolve in this sandbox",
                code="call_failed",
            )
    # No bundle process can be named `_handlers`, so this never meets a process's own directory.
    scratch = world_scratch_dir(work_directory, world_index, "_handlers")
    scratch.mkdir(parents=True, exist_ok=True)
    if resolved is not None:
        os.chown(scratch, resolved.pw_uid, resolved.pw_gid)
        scratch.chmod(0o700)
        if source is not None:
            _open_source_to(source, resolved.pw_gid)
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
        environment, directory = dict(agent.environment), agent.cwd
        chosen = _interpreter(agent)
        python = chosen.python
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
            init = {"import_paths": paths, "most_bytes": MAX_MESSAGE_BYTES, **({"report_start": True} if agent else {})}
            _write_init(process.stdin.fileno(), json.dumps(init).encode("utf-8"))
    except BaseException:
        HandlerChild(process, parent_end, leaf).close()
        raise
    child = HandlerChild(process, parent_end, leaf)
    if agent is None:
        return child
    try:
        child.started = _read_started(parent_end)
    except (OSError, EOFError, ValueError) as exc:
        child.close()
        raise CallAborted(f"handler_child_failed: {type(exc).__name__}: {exc}", code="call_failed") from exc
    # The agent's code needs the agent's packages: a child on another interpreter fails every call it is given, which
    # would read as the world refusing them. It is ours, and stops here.
    wrong = _wrong_interpreter(child.started, chosen)
    if wrong:
        child.close()
        raise CallAborted(wrong, code="call_failed")
    return child
