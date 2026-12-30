"""Run environment-authored Python outside the process that calls it.

A designed environment's handlers, setup, readiness and checks are written by a model, and a
document the person uploaded can steer that model. In process, that code can reach everything the
calling process holds: the builder's model credentials, its platform capability, a run's provider
secrets. A source check cannot close that (`collections._sys.modules['os']` is one of many ways
round it), so the code runs in a child process instead. `ALK_HANDLER_ISOLATION` says which:

- `namespace`, also what an unset or blank value means: the child starts in a user namespace as a
  uid the sandbox user does not own, with an empty environment, no network, and empty mounts over
  `/work`, `/run`, `/home` and `/tmp`. It cannot read the builder's files, its environment or its
  peers' `/proc`. When the namespace cannot be created the call fails; it never falls back.
- `process`: the same child without the namespace, for a host that has none (a laptop). It does
  not see the caller's environment, and nothing more. The local `design run` command sets it when
  nothing else is set.
- `in-process`: the code runs in the calling process, with nothing between it and the caller.
  Only for a host that runs nothing it did not write, such as a test suite; never the default.

Any other value is refused. Outside bundle proofs, a local world's own agent bindings may run in process.

The setting covers what reaches this module: an isolated world's handler calls (`world.isolated`
governs handler dispatch via `execution_mode(world)`), a release's tool server (`world_tools`),
and the setup, readiness and checks run through `checks` and `folder` (which use
`authored_execution_mode(world)`, isolating authored code whenever `ALK_HANDLER_ISOLATION` is
explicitly set or hosted isolation is required, regardless of `world.isolated`). Hosted and
untrusted proofs always require the namespace; explicit `ALK_HANDLER_ISOLATION=process` is honored
only inside trusted local entrypoints (`trusted_local_run`, such as local `design run` or local
CLI runs without `ALK_PROCESS_ISOLATION=required`). Scheduled phases run in `phase_worker` with a
separate OS identity. Only native HTTP phases need the world's network.

The child reaches a handler's database, or setup and checks' documented world methods, only through
requests this process answers on the real world. Messages are JSON lines (see `handler_child`);
nothing the child sends is unpickled. Handlers take an idle child from a small pool and put it back,
so a server with a thread per request keeps only a few. Each setup or check gets a fresh child, so
its nested `world.call()` uses a separate handler process and cannot deadlock.
"""

from __future__ import annotations

import atexit
import contextlib
import contextvars
import json
import os
import pwd
import selectors
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import fields
from pathlib import Path
from typing import Any

from .handler_child import (
    DB_PUBLIC_METHODS,
    HOSTED_METHODS,
    AuthoredOutcome,
    decode,
    encode,
)

MODES = ("namespace", "process")
# The explicit opt-out: the environment's code runs in the calling process.
IN_PROCESS = "in-process"
# The ranges `newuidmap` lets each user map ids from; the hosted image gives one to every user that
# runs handlers. An id from it owns nothing, so the builder's 0700 directories are closed to it.
_SUBUID = Path("/etc/subuid")
_SUBGID = Path("/etc/subgid")
_HIDDEN = ("/run", "/work", "/home", "/tmp")
_CHILD = (Path(__file__).with_name("handler_child.py")).read_text(encoding="utf-8")
# The child's one kit module, sent over stdin during bootstrap (rather than argv, which caps at
# 128 KiB on Linux MAX_ARG_STRLEN) because the namespace hides the checkout.
_WORLD_DOOR = (Path(__file__).parent.parent / "world_door.py").read_text(
    encoding="utf-8"
)
# A handler is a few queries; a proof calls hundreds. Long enough for neither to trip it.
DEFAULT_TIMEOUT_SECONDS = 60.0
# What one message from the child may hold, so a handler cannot exhaust the caller's memory.
_MOST_MESSAGE_BYTES = 32 * 1024 * 1024
# What is kept of a child's stderr, for the error that says why it exited.
_STDERR_TAIL_BYTES = 4096
# Idle handler children kept for the next call; one more concurrent call than this starts its own.
_MOST_IDLE = 4
_NO_NAMESPACE_HINT = (
    "Bundle proofs require working user namespaces. "
    "ALK_HANDLER_ISOLATION=process is only an option for trusted local runs."
)
_LOCAL_NO_NAMESPACE_HINT = (
    "This computer cannot isolate scenario code. If you trust that code, set "
    "ALK_HANDLER_ISOLATION=process in your shell to run it without a sandbox. "
    "A .env in an agent's folder cannot set it."
)
_PROCESS_MODE_WARNING = (
    "warning: ALK_HANDLER_ISOLATION=process: handler, setup, ready and check code runs without "
    "a sandbox. It can read your files and use the network. Use it only for code you trust."
)


class HandlerFault(Exception):
    """A handler that crashed in the child. Subclassed per call with the handler's own exception
    names, so an outcome reads (and a refusal signature matches) as it would in process."""


class HandlerTimeout(HandlerFault):
    pass


class HandlerHostError(RuntimeError):
    """The child could not be started or stopped answering: an infrastructure fault."""


def isolation_mode() -> str | None:
    """`ALK_HANDLER_ISOLATION`, checked: `namespace` when unset or blank, `process`, or None for
    the explicit `in-process` opt-out. Anything else raises rather than guess."""
    mode = os.environ.get("ALK_HANDLER_ISOLATION", "").strip()
    if not mode:
        return "namespace"
    if mode == IN_PROCESS:
        return None
    if mode not in MODES:
        raise HandlerHostError(
            f"ALK_HANDLER_ISOLATION={mode!r}; "
            f"use one of {', '.join((*MODES, IN_PROCESS))}"
        )
    return mode


proving = contextvars.ContextVar("proving_bundle", default=False)
trusted_local = contextvars.ContextVar("trusted_local_run", default=False)


@contextlib.contextmanager
def proving_bundle():
    """Offline proofs restore ordinary worlds whose manifest cannot decide our trust boundary."""
    token = proving.set(True)
    try:
        yield
    finally:
        proving.reset(token)


@contextlib.contextmanager
def trusted_local_run():
    """Mark a trusted local CLI entrypoint so explicit `ALK_HANDLER_ISOLATION=process` is honored
    when hosted isolation (`ALK_PROCESS_ISOLATION=required` / `PER_USER`) is not enabled.

    Only a command a person starts on their own computer may enter it. Code that a server also
    calls with somebody else's source must not."""
    token = trusted_local.set(True)
    try:
        yield
    finally:
        trusted_local.reset(token)


@contextlib.contextmanager
def own_code_run():
    """`trusted_local_run` for a command that takes a person's own agent or environment: it says
    what choosing `process` gives up."""
    with trusted_local_run():
        if _allow_local_process_mode():
            print(_PROCESS_MODE_WARNING, file=sys.stderr, flush=True)
        yield


def require_isolation() -> None:
    """Raise `HandlerHostError` when this run's scenario code could not start, so that a run can
    stop before it pays for a model. `in-process` is for test suites, which have no namespace."""
    if _allow_local_process_mode() or isolation_mode() is None:
        return
    command = namespace_command([sys.executable, "-I", "-c", "pass"])
    # When the kernel refuses the namespace, `unshare` can exit and leave the process it forked to
    # map the ids, which keeps every stream it was given open. So nothing here waits on a pipe, and
    # the whole group is ended.
    with tempfile.TemporaryFile() as output:
        try:
            probe = subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=output,
                env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"},
                cwd="/",
                start_new_session=True,
            )
        except OSError as exc:
            raise HandlerHostError(
                f"could not start the isolated handler process (namespace): {exc}; "
                f"{_no_namespace_hint()}"
            ) from exc
        try:
            failed = probe.wait(DEFAULT_TIMEOUT_SECONDS) != 0
        except subprocess.TimeoutExpired:
            failed = True
        finally:
            with contextlib.suppress(OSError):
                os.killpg(probe.pid, signal.SIGKILL)
        if failed:
            output.seek(0)
            said = output.read().decode("utf-8", "replace")[-600:].strip()
            raise HandlerHostError(
                "the isolated handler process (namespace) "
                + ("did not start" if probe.returncode is None else "exited")
                + (f"; {said}" if said else "")
                + f"; {_no_namespace_hint()}"
            )


def _no_namespace_hint() -> str:
    if trusted_local.get() and not _hosted_isolation_required():
        return _LOCAL_NO_NAMESPACE_HINT
    return _NO_NAMESPACE_HINT


def _hosted_isolation_required() -> bool:
    from ..privilege import (
        ISOLATION_ENV,
        IsolationMode,
        isolation_mode as process_isolation_mode,
    )

    return (
        os.environ.get(ISOLATION_ENV, "").strip().lower() == "required"
        or process_isolation_mode() is IsolationMode.PER_USER
    )


def _allow_local_process_mode() -> bool:
    return (
        trusted_local.get()
        and not _hosted_isolation_required()
        and isolation_mode() == "process"
    )


def phase_worker_uses_namespace() -> bool:
    """Whether `phase_worker` must run inside a user/mount namespace.

    Hosted and untrusted runs always require the namespace. Only a trusted local entrypoint
    with explicit `ALK_HANDLER_ISOLATION=process` and no hosted isolation requirement may run
    the stripped `-I` worker directly as a child process.
    """
    return not _allow_local_process_mode()


def execution_mode(world: Any) -> str | None:
    """Choose `namespace`, `process`, or `None` (in-process) for `world`.

    Worlds with `requires_namespace=True` (hosted worlds and bundle proofs) require `namespace`
    unless invoked inside `trusted_local_run()` with explicit `ALK_HANDLER_ISOLATION=process`
    and no hosted isolation requirement. They never fall back to `in-process`.
    """
    if getattr(world, "requires_namespace", False) is True:
        if _allow_local_process_mode():
            return "process"
        return "namespace"
    return isolation_mode() if getattr(world, "isolated", False) else None


def authored_execution_mode(world: Any) -> str | None:
    """Select isolation mode for environment-authored setup, ready, and check code.

    Unlike source-bound handlers (`world.isolated`), authored setup/ready/check code never
    imports customer source code and only talks to the restricted `_World` RPC proxy.
    - Worlds with `requires_namespace=True` always require `namespace` (unless
      `_allow_local_process_mode()` applies); they never run in-process.
    - When `ALK_HANDLER_ISOLATION` is explicitly set:
      - Under hosted isolation (`_hosted_isolation_required()`), `namespace` is enforced
        except for the explicit `in-process` test opt-out (consistent with `execution_mode`
        and container-only per-user tests).
      - Otherwise `isolation_mode()` is honored for ALL worlds regardless of `world.isolated`.
    - When `ALK_HANDLER_ISOLATION` is unset:
      - Under hosted isolation (`_hosted_isolation_required()`), require `namespace`.
      - Locally outside hosted isolation (e.g., macOS CLI runs on source-bound worlds
        without `unshare`), preserve `world.isolated` gating.
    """
    if getattr(world, "requires_namespace", False) is True:
        if _allow_local_process_mode():
            return "process"
        return "namespace"
    explicit = os.environ.get("ALK_HANDLER_ISOLATION", "").strip()
    if explicit:
        mode = isolation_mode()
        if _hosted_isolation_required() and mode is not None:
            return "namespace"
        return mode
    if _hosted_isolation_required():
        return "namespace"
    return isolation_mode() if getattr(world, "isolated", False) else None


def parse_subordinate_ranges(text: str) -> dict[str, list[range]]:
    """Parse `/etc/subuid` or `/etc/subgid` lines into `{owner: [range(...), ...]}`.

    Rejects numeric-UID owners and overlapping ranges across different users.
    """
    parsed: dict[str, list[range]] = {}
    seen_ranges: list[tuple[str, range]] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        owner, _, rest = line.partition(":")
        start, _, count = rest.partition(":")
        if not owner:
            continue
        if owner.isdigit():
            raise HandlerHostError(f"numeric owner {owner!r} is not allowed in subordinate ranges")
        if not (start.isdigit() and count.isdigit() and int(count) > 0):
            continue
        new_range = range(int(start), int(start) + int(count))
        for prev_owner, prev_range in seen_ranges:
            if prev_owner != owner and prev_range.start < new_range.stop and new_range.start < prev_range.stop:
                raise HandlerHostError(
                    f"overlapping subordinate range between {prev_owner!r} ({prev_range}) and {owner!r} ({new_range})"
                )
        seen_ranges.append((owner, new_range))
        parsed.setdefault(owner, []).append(new_range)
    return parsed


def check_subordinate_ranges(
    subuid_path: Path = _SUBUID,
    subgid_path: Path = _SUBGID,
) -> None:
    """Verify the hosted image's subordinate uid/gid allocation matches expectations."""
    for path in (subuid_path, subgid_path):
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise HandlerHostError(f"could not read {path}: {exc}") from exc
        ranges = parse_subordinate_ranges(text)
        if ranges.get("svc-control") != [range(165536, 165536 + 65536)]:
            raise HandlerHostError(f"{path}: unexpected svc-control range {ranges.get('svc-control')!r}")
        if ranges.get("svc-tools") != [range(655360, 655361)]:
            raise HandlerHostError(f"{path}: unexpected svc-tools range {ranges.get('svc-tools')!r}")
        for user in ("svc-agent", "svc-data", "svc-door", "svc-browser"):
            if user in ranges:
                raise HandlerHostError(f"{path}: unexpected subordinate range for {user!r}: {ranges[user]!r}")


def _subordinate_id(ranges: Path) -> int:
    """The first id the current user may map: `newuidmap` refuses one from another user's range,
    and the sandbox user and a world's tool server are different users."""
    uid = os.getuid()
    owners = {str(uid)}
    try:
        owners.add(pwd.getpwuid(uid).pw_name)
    except KeyError:
        pass
    try:
        lines = ranges.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise HandlerHostError(
            f"could not read {ranges}: {exc}; {_no_namespace_hint()}"
        ) from exc
    for line in lines:
        owner, _, rest = line.strip().partition(":")
        start, _, count = rest.partition(":")
        if owner in owners and start.isdigit() and count.isdigit() and int(count) > 0:
            return int(start)
    raise HandlerHostError(
        f"user {uid} has no range in {ranges}, so it cannot isolate handlers; "
        f"{_no_namespace_hint()}"
    )


def _source_handler_identity() -> dict[str, Any]:
    from ..privilege import IsolationMode, isolation_mode

    if isolation_mode() is not IsolationMode.PER_USER:
        return {}
    from ..bundle_v2 import ProcessUser
    from ..process_runtime import _as_declared_user

    user = ProcessUser.SVC_AGENT.value
    return _as_declared_user({"user": user, "group": user})


_SOURCE_COPY_IGNORE = frozenset({".git", "node_modules", ".venv", "__pycache__"})


def _source_readable(path: Path) -> bool:
    mode = path.lstat().st_mode
    if stat.S_ISDIR(mode):
        return mode & 0o005 == 0o005 and all(
            _source_readable(child)
            for child in path.iterdir()
            if child.name not in _SOURCE_COPY_IGNORE
        )
    return stat.S_ISLNK(mode) or bool(mode & stat.S_IROTH)


def prepare_mountable_source(
    source: Path | None,
) -> tuple[Path | None, tempfile.TemporaryDirectory[str] | None]:
    """Return `(root, scratch)` where `root` is readable by the isolated child.

    When `source` is already world-readable (ignoring VCS, dependency, and cache directories),
    returns `(source, None)` without copying. Otherwise stages a readable copy into a private
    temporary directory that the caller cleans up when done.
    """
    if source is None or _source_readable(source):
        return source, None

    from ..user_files import copy_tree

    # Only the child gets the inner tree as its cwd, behind a private temporary directory.
    scratch = tempfile.TemporaryDirectory()
    try:
        staged = Path(scratch.name) / "source"
        copy_tree(source, staged, ignore=_SOURCE_COPY_IGNORE)
        staged.chmod(0o755)
        for path in staged.rglob("*"):
            if not path.is_symlink():
                path.chmod(0o755 if path.stat().st_mode & 0o111 else 0o644)
    except BaseException:
        scratch.cleanup()
        raise
    return staged, scratch


@contextlib.contextmanager
def mountable_source(source: Path | None):
    staged, scratch = prepare_mountable_source(source)
    try:
        yield staged
    finally:
        if scratch is not None:
            scratch.cleanup()


def _command(mode: str, *, mapped_user: bool = False, source: bool = False) -> list[str]:
    python = [sys.executable, "-B", "-I", "-c", _CHILD]
    if mode == "process":
        return python
    return namespace_command(python, mapped_user=mapped_user, source=source)


def namespace_command(
    python: list[str], *, network: bool = False, mapped_user: bool = False, source: bool = False
) -> list[str]:
    mounts = []
    for path in _HIDDEN:
        mounts.append(f"mount -t tmpfs -o size=1m,mode=0755 none {path}")
        if source and path == "/run":
            # Keep only the agent tree visible when its parent is hidden.
            mounts.extend([
                "mkdir /run/source",
                "mount --no-canonicalize -o bind,ro . /run/source",
                "cd /run/source",
            ])
    hide = "; ".join(mounts)
    mapping = ["--map-root-user"] if mapped_user else [
        f"--map-users=0:{_subordinate_id(_SUBUID)}:1",
        f"--map-groups=0:{_subordinate_id(_SUBGID)}:1",
        "--setuid=0",
        "--setgid=0",
    ]
    return [
        "unshare",
        "--user",
        *mapping,
        *([] if network else ["--net"]),
        "--mount",
        "--",
        "/bin/sh",
        "-ec",
        f'{hide}; exec "$@"',
        "handler-child",
        "setpriv",
        "--no-new-privs",
        "--bounding-set=-all",
        *python,
    ]


class _Child:
    def __init__(self, mode: str, *, source_root: Path | None = None) -> None:
        self.mode = mode
        identity = _source_handler_identity() if source_root and mode == "namespace" else {}
        try:
            command = (
                _command(mode, mapped_user=bool(identity), source=True)
                if source_root
                else _command(mode)
            )
            self.process = subprocess.Popen(
                command,
                **identity,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env={
                    "PATH": "/usr/bin:/bin",
                    "LANG": "C.UTF-8",
                    "PYTHONDONTWRITEBYTECODE": "1",
                },
                cwd=source_root or "/",
                close_fds=True,
            )
        except OSError as exc:
            raise HandlerHostError(
                f"could not start the isolated handler process ({mode}): {exc}"
                + (f"; {_no_namespace_hint()}" if mode == "namespace" else "")
            ) from exc
        self.selector = selectors.DefaultSelector()
        self.selector.register(self.process.stdout, selectors.EVENT_READ)
        self.buffer = b""
        # Drained always: a child blocked on a full stderr pipe would never answer.
        self.stderr = b""
        self.drain = threading.Thread(target=self._drain_stderr, daemon=True)
        self.drain.start()
        try:
            self.send({"world_door": _WORLD_DOOR})
        except Exception:
            self.close()
            raise

    def _drain_stderr(self) -> None:
        stream = self.process.stderr
        while chunk := os.read(stream.fileno(), 65536):
            self.stderr = (self.stderr + chunk)[-_STDERR_TAIL_BYTES:]
        stream.close()

    def send(self, message: dict[str, Any]) -> None:
        try:
            self.process.stdin.write((json.dumps(message) + "\n").encode("utf-8"))
            self.process.stdin.flush()
        except (BrokenPipeError, OSError) as exc:
            raise HandlerHostError(self._died(exc)) from exc

    def receive(self, deadline: float) -> dict[str, Any]:
        while b"\n" not in self.buffer:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise HandlerTimeout("the isolated process did not finish in time")
            if not self.selector.select(remaining):
                continue
            chunk = os.read(self.process.stdout.fileno(), 1024 * 1024)
            if not chunk:
                raise HandlerHostError(self._died(None))
            self.buffer += chunk
            if len(self.buffer) > _MOST_MESSAGE_BYTES:
                raise HandlerHostError("the isolated handler sent an oversized message")
        line, self.buffer = self.buffer.split(b"\n", 1)
        try:
            message = json.loads(line)
        except ValueError:
            message = None
        if not isinstance(message, dict):
            raise HandlerHostError("the isolated handler sent a malformed message")
        return message

    def _died(self, exc: BaseException | None) -> str:
        try:
            self.process.wait(timeout=2)
            self.drain.join(timeout=2)
        except subprocess.TimeoutExpired:
            pass
        stderr = self.stderr.decode("utf-8", "replace")[-600:]
        return (
            f"the isolated handler process ({self.mode}) exited"
            + (f": {exc}" if exc else "")
            + (f"; {stderr.strip()}" if stderr.strip() else "")
            # `unshare` starts on a host that then refuses the namespace (a restricted kernel, a
            # container's seccomp profile) and exits; its stderr alone does not say what to set.
            + (f"; {_no_namespace_hint()}" if self.mode == "namespace" else "")
        )

    def close(self) -> None:
        self.selector.close()
        if self.process.poll() is None:
            self.process.kill()
        try:
            self.process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        for stream in (self.process.stdin, self.process.stdout):
            try:
                stream.close()
            except OSError:
                pass


_idle: list[_Child] = []
_idle_lock = threading.Lock()


def _take(mode: str) -> _Child:
    with _idle_lock:
        child = next((one for one in _idle if one.mode == mode), None)
        if child is not None:
            _idle.remove(child)
    if child is None:
        return _Child(mode)
    if child.process.poll() is not None:
        child.close()
        return _take(mode)
    return child


def _put_back(child: _Child) -> None:
    with _idle_lock:
        if len(_idle) < _MOST_IDLE:
            _idle.append(child)
            return
    child.close()


@atexit.register
def _close_all() -> None:
    with _idle_lock:
        children = list(_idle)
        _idle.clear()
    for child in children:
        child.close()


def _answer(db: Any, request: dict[str, Any]) -> dict[str, Any]:
    method = request.get("method")
    if method not in DB_PUBLIC_METHODS:
        return {"error": {"type": "AttributeError", "message": f"db has no {method!r}"}}
    try:
        value = getattr(db, method)(
            *decode(request["args"]), **decode(request["kwargs"])
        )
    except Exception as exc:  # noqa: BLE001 - the handler sees the store's error, as in process
        return {"error": {"type": type(exc).__name__, "message": str(exc)}}
    return {"reply": encode(value)}


def _call_record(value: Any) -> dict[str, Any]:
    from .runtime import Call

    return {
        item.name: getattr(value, item.name)
        for item in fields(Call)
        if hasattr(value, item.name)
    }


def _answer_world(world: Any, request: dict[str, Any]) -> dict[str, Any]:
    method = request.get("method")
    if not isinstance(method, str) or method not in {
        "state", "query", "put", "change", "drop", "call", "events",
        *HOSTED_METHODS,
    }:
        return {
            "error": {"type": "AttributeError", "message": f"world has no {method!r}"}
        }
    try:
        value = getattr(world, method)(
            *decode(request["args"]), **decode(request["kwargs"])
        )
    except Exception as exc:  # noqa: BLE001 - authored code sees the world's own refusal
        return {"error": {"type": type(exc).__name__, "message": str(exc)}}
    return {"reply": encode(_call_record(value) if method == "call" else value)}


def _rebuild(raised: dict[str, Any]) -> Exception:
    from .runtime import ToolError

    names = [str(name) for name in raised.get("mro") or []]
    message = str(raised.get("message") or "")
    if "ToolError" in names:
        # An agent's own ToolError is matched by name in process, whatever category it carries: so it is here, without
        # one. Only the world's own ToolError checks its category.
        category = raised.get("category") if raised.get("own") else None
        try:
            refusal = ToolError(message, category=category)
        except ValueError as exc:
            # In process the bad category raised inside the handler: a crash, not a refusal.
            return type("ValueError", (HandlerFault,), {})(str(exc))
        # A fault the world simulates on purpose (a rival booking, a commit whose reply was lost)
        # keeps what it wrote; every other refusal is rolled back with the call.
        refusal.keep_writes = bool(raised.get("keep_writes"))
        return refusal
    built: type[Exception] = HandlerFault
    for name in reversed(names):
        if name not in {"object", "BaseException", "Exception"}:
            built = type(name, (built,), {})
    return built(message)


def run_handler(
    source: str,
    name: str,
    arguments: dict[str, Any],
    db: Any,
    *,
    mode: str,
    source_root: Path | None = None,
    paths: list[str] | None = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> Any:
    """Run one handler in an isolated child: its value, or the exception it raised (a refusal as
    the world's ToolError, anything else as a HandlerFault named like the original)."""
    child = _Child(mode, source_root=source_root) if source_root else _take(mode)
    deadline = time.monotonic() + timeout
    # A child that ran out its time or broke the protocol cannot be trusted with the next call.
    trusted = False
    try:
        call: dict[str, Any] = {"source": source, "name": name, "args": encode(arguments)}
        if source_root:
            call["import_paths"] = paths or []
            call["session"] = encode(db.session)
            if db.state is not None:
                call["state"] = encode(db.state)
        child.send({"call": call})
        while True:
            message = child.receive(deadline)
            if "db" in message:
                child.send(_answer(db, message["db"]))
                continue
            if "result" not in message and "raised" not in message:
                raise HandlerHostError("the isolated handler sent a malformed message")
            if source_root and "session" in message:
                session = decode(message["session"])
                if not isinstance(session, dict):
                    raise HandlerHostError("the isolated handler sent a malformed session")
                db.session.clear()
                db.session.update(session)
            if "state" in call and "state" in message:
                db.state = decode(message["state"])
            if "result" in message:
                value = decode(message["result"])
                trusted = True
                return value
            raised = _rebuild(message["raised"])
            trusted = True
            raise raised
    finally:
        if trusted and not source_root:
            _put_back(child)
        else:
            child.close()


def run_authored(
    source: str,
    world: Any,
    *,
    kind: str,
    name: str,
    calls: Any = (),
    reference: Any = (),
    mode: str,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> AuthoredOutcome:
    """Run environment-authored scenario code in its own isolated child. What that code did is the
    outcome; a child that could not run it (HandlerHostError) or finish it in time (HandlerTimeout)
    is raised, because it is no verdict: read as a check that failed, it would also prove a check
    that has to fail."""
    child = _Child(mode)
    deadline = time.monotonic() + timeout
    try:
        authored: dict[str, Any] = {
            "source": source,
            "kind": kind,
            "name": name,
            "calls": [encode(_call_record(one)) for one in calls],
            "reference": encode(list(reference)),
        }
        if hasattr(world, "capabilities"):
            authored["capabilities"] = list(world.capabilities)
        if hasattr(world, "world_index"):
            authored.update(
                has_world_index=True,
                world_index=world.world_index,
            )
        if hasattr(world, "rng"):
            authored["rng"] = encode(world.rng.getstate())
        child.send(
            {
                "authored": authored,
            }
        )
        while True:
            message = child.receive(deadline)
            if "world" in message:
                child.send(_answer_world(world, message["world"]))
            elif "outcome" in message:
                outcome = message["outcome"]
                if not isinstance(outcome, dict):
                    raise HandlerHostError(
                        "the isolated authored-code process sent a malformed outcome"
                    )
                if "rng" in outcome and hasattr(world, "rng"):
                    world.rng.setstate(decode(outcome["rng"]))
                return AuthoredOutcome(
                    ok=bool(outcome.get("ok")),
                    said=str(outcome.get("said") or ""),
                    broken=bool(outcome.get("broken")),
                    unmeasured=str(outcome.get("unmeasured") or ""),
                )
            else:
                raise HandlerHostError(
                    "the isolated authored-code process sent a malformed message"
                )
    except (HandlerHostError, HandlerTimeout):
        raise
    except Exception as failed:  # noqa: BLE001 - a value the code sent back that cannot be used
        said = (
            f"the check raised {type(failed).__name__}: {str(failed)[:200]}"
            if kind in {"check", "world-check"}
            else f"{name} raised {type(failed).__name__}: {failed}"
        )
        return AuthoredOutcome(False, said, broken=True)
    finally:
        child.close()
