"""In-sandbox stateful Python kernel lifecycle for ``NotebookCellsRunner``.

Architecture invariant (INV-6):
- NEVER imports or creates nested remote sandboxes. ALK already serves inside the
  sandbox, so each episode launches a local stateful kernel process directly.
- Primary backend: local ``ipykernel`` via ``jupyter_client.KernelManager`` when
  installed (provided by the ``notebook`` / ``port-envs`` extras).
- Fallback backend: bounded stateful Python subprocess kernel using the exact same
  ``_shell_exec`` primitives (scrubbed env, POSIX rlimits, ``start_new_session=True``,
  optional ``run_as_user`` privilege drop, hard per-cell wall-clock timeout, and
  process-group SIGKILL on teardown) for minimal dev virtualenvs where ``ipykernel``
  is absent. Set ``require_ipykernel=True`` in hosted mode to fail closed instead.
"""

from __future__ import annotations

import importlib.util
import json
import os
import queue
import select
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Protocol

from ..._errors import BenchError
from .._shell_exec import (
    MAX_TOOL_OUTPUT_BYTES,
    _chown_tree,
    _kill_pgid,
    _make_rlimit_preexec,
    _resolve_user_uid_gid,
    _scrubbed_env,
)
from .state import CellResult

DEFAULT_CELL_TIMEOUT_SECONDS = 30.0
DEFAULT_KERNEL_STARTUP_TIMEOUT_SECONDS = 20.0
DEFAULT_KERNEL_CPU_BUDGET_SECONDS = 300.0

# Ported verbatim from FineEnvs 00-environments-101/envs/jupyter/core/e2b_sandbox.py
# (Apache-2.0): patches matplotlib.pyplot.show() to always render through
# IPython.display.Image so PNGs land in cell images rather than vanishing.
MATPLOTLIB_SETUP_CODE = """\
import matplotlib.pyplot as plt

def _patched_show(*args, **kwargs):
    import matplotlib.pyplot as _plt
    from IPython.display import display as _disp, Image as _Img
    import io as _io
    figs = [_plt.figure(n) for n in _plt.get_fignums()]
    if not figs:
        return
    for fig in figs:
        buf = _io.BytesIO()
        fig.savefig(buf, format='png', bbox_inches='tight', dpi=100)
        buf.seek(0)
        _disp(_Img(data=buf.read()))
    _plt.close('all')

plt.show = _patched_show
del _patched_show
"""

# Dedicated pipe-framed stateful Python worker used ONLY when ipykernel/jupyter_client
# are not installed in a minimal local dev venv (and require_ipykernel=False).
_SUBPROCESS_KERNEL_WORKER = r"""
import ast
import base64
import io
import json
import os
import sys
import traceback

req_fd = int(sys.argv[1])
resp_fd = int(sys.argv[2])
max_bytes = int(sys.argv[3])

req_in = os.fdopen(req_fd, "r", encoding="utf-8", buffering=1)
resp_out = os.fdopen(resp_fd, "w", encoding="utf-8", buffering=1)

namespace = {"__name__": "__main__"}
exec_count = 0
captured_images = []

def _install_matplotlib_hook():
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as _plt
    except Exception:
        return
    def _patched_show(*args, **kwargs):
        figs = [_plt.figure(n) for n in _plt.get_fignums()]
        if not figs:
            return
        for fig in figs:
            buf = io.BytesIO()
            fig.savefig(buf, format="png", bbox_inches="tight", dpi=100)
            buf.seek(0)
            captured_images.append(base64.b64encode(buf.read()).decode("ascii"))
        _plt.close("all")
    _plt.show = _patched_show

_install_matplotlib_hook()

def _cap(text):
    raw = text.encode("utf-8", errors="replace")
    if len(raw) > max_bytes:
        return raw[:max_bytes].decode("utf-8", errors="replace") + f"\n... [truncated at {max_bytes} bytes]"
    return text

for raw_line in req_in:
    line = raw_line.strip()
    if not line:
        continue
    payload = json.loads(line)
    if payload.get("op") == "shutdown":
        break
    code = str(payload.get("code") or "")
    exec_count += 1
    captured_images.clear()
    stdout_buf = io.StringIO()
    stderr_buf = io.StringIO()
    text_results = []
    error_str = None
    error_name = None
    success = True

    old_stdout, old_stderr = sys.stdout, sys.stderr
    sys.stdout, sys.stderr = stdout_buf, stderr_buf
    try:
        tree = ast.parse(code, filename=f"<cell-{exec_count}>", mode="exec")
        last_expr = None
        if tree.body and isinstance(tree.body[-1], ast.Expr):
            last_expr = ast.Expression(body=tree.body.pop().value)
        if tree.body:
            exec(compile(tree, f"<cell-{exec_count}>", "exec"), namespace)
        if last_expr is not None:
            val = eval(compile(last_expr, f"<cell-{exec_count}>", "eval"), namespace)
            if val is not None:
                text_results.append(repr(val))
    except BaseException as exc:
        if isinstance(exc, SystemExit):
            error_name = "SystemExit"
            error_str = f"SystemExit: {exc.code}"
        else:
            error_name = type(exc).__name__
            tb_text = traceback.format_exc()
            error_str = f"{error_name}: {exc}\n{tb_text}"
        success = False
    finally:
        sys.stdout, sys.stderr = old_stdout, old_stderr

    resp = {
        "stdout": _cap(stdout_buf.getvalue()),
        "stderr": _cap(stderr_buf.getvalue()),
        "error": _cap(error_str) if error_str is not None else None,
        "error_name": error_name,
        "text_results": [_cap(t) for t in text_results],
        "images": list(captured_images),
        "execution_count": exec_count,
        "success": success,
    }
    resp_out.write(json.dumps(resp) + "\n")
    resp_out.flush()
"""


def is_ipykernel_available() -> bool:
    """Return True iff both ``jupyter_client`` and ``ipykernel`` are importable."""
    return (
        importlib.util.find_spec("jupyter_client") is not None
        and importlib.util.find_spec("ipykernel") is not None
    )


def _popen_user_kwargs(run_as_user: str | None) -> dict[str, Any]:
    if not run_as_user:
        return {}
    uid, gid = _resolve_user_uid_gid(run_as_user)
    if os.geteuid() != uid or os.getegid() != gid:
        return {"user": uid, "group": gid, "extra_groups": []}
    return {}


class KernelSession(Protocol):
    """Minimal lifecycle interface shared by ``IpykernelSession`` and fallback kernel."""

    @property
    def backend(self) -> str: ...

    @property
    def is_alive(self) -> bool: ...

    def execute(
        self, code: str, *, timeout_seconds: float | None = None
    ) -> CellResult: ...

    def shutdown(self) -> None: ...


class IpykernelSession:
    """In-sandbox local ``ipykernel`` session managed via ``jupyter_client.KernelManager``."""

    backend: str = "ipykernel"

    def __init__(
        self,
        workspace_dir: Path,
        *,
        cell_timeout_seconds: float = DEFAULT_CELL_TIMEOUT_SECONDS,
        startup_timeout_seconds: float = DEFAULT_KERNEL_STARTUP_TIMEOUT_SECONDS,
        run_as_user: str | None = None,
        tracked_pgids: set[int] | None = None,
        max_output_bytes: int = MAX_TOOL_OUTPUT_BYTES,
        _kernel_manager_factory: Any | None = None,
    ) -> None:
        self._workspace_dir = Path(workspace_dir).resolve()
        self._cell_timeout_seconds = float(cell_timeout_seconds)
        self._startup_timeout_seconds = float(startup_timeout_seconds)
        self._run_as_user = run_as_user
        self._tracked_pgids = tracked_pgids
        self._max_output_bytes = int(max_output_bytes)
        self._km_factory = _kernel_manager_factory

        self._runtime_dir: Path | None = None
        self._km: Any = None
        self._kc: Any = None
        self._pgid: int | None = None
        self._closed = False
        self._start()

    def _start(self) -> None:
        if self._km_factory is not None:
            km_cls = self._km_factory
        else:
            if not is_ipykernel_available():
                raise BenchError(
                    "ipykernel and jupyter_client>=8 are required for IpykernelSession; "
                    "install the 'notebook' extra"
                )
            from jupyter_client import KernelManager as km_cls  # type: ignore[no-redef]

        runtime_dir = Path(
            tempfile.mkdtemp(prefix="alk_nb_rt_", dir=str(self._workspace_dir.parent))
        )
        ipython_dir = runtime_dir / "ipython"
        ipython_dir.mkdir(parents=True, exist_ok=True)
        self._runtime_dir = runtime_dir

        popen_extra = _popen_user_kwargs(self._run_as_user)
        if self._run_as_user:
            uid, gid = _resolve_user_uid_gid(self._run_as_user)
            _chown_tree(runtime_dir, uid, gid)

        env = _scrubbed_env(
            self._workspace_dir,
            extra={
                "JUPYTER_RUNTIME_DIR": str(runtime_dir),
                "JUPYTER_DATA_DIR": str(runtime_dir / "data"),
                "IPYTHONDIR": str(ipython_dir),
            },
        )
        cpu_budget = max(
            DEFAULT_KERNEL_CPU_BUDGET_SECONDS, self._cell_timeout_seconds * 10.0
        )
        km = km_cls(kernel_name="python3")
        try:
            km.start_kernel(
                cwd=str(self._workspace_dir),
                env=env,
                start_new_session=True,
                preexec_fn=_make_rlimit_preexec(cpu_budget),
                **popen_extra,
            )
            proc = getattr(km, "kernel", None)
            if proc is None:
                provisioner = getattr(km, "provisioner", None)
                proc = getattr(provisioner, "process", None)
            pid = getattr(proc, "pid", None)
            if isinstance(pid, int) and pid > 0:
                self._pgid = pid
                if self._tracked_pgids is not None:
                    self._tracked_pgids.add(pid)

            kc = km.client()
            kc.start_channels()
            kc.wait_for_ready(timeout=self._startup_timeout_seconds)
            self._km = km
            self._kc = kc
        except Exception as exc:
            self._km = km
            self.shutdown()
            raise BenchError(f"failed to start ipykernel session: {exc}") from exc

        # Run upstream matplotlib show-patch setup verbatim; tolerate absent matplotlib.
        setup_res = self._execute_raw(
            MATPLOTLIB_SETUP_CODE,
            timeout_seconds=min(self._cell_timeout_seconds, 15.0),
            store_history=False,
        )
        if not setup_res.success and setup_res.error_name not in (
            "ModuleNotFoundError",
            "ImportError",
        ):
            # Non-fatal if matplotlib backend cannot initialize in headless env
            pass

    @property
    def is_alive(self) -> bool:
        if self._closed or self._km is None:
            return False
        try:
            return bool(self._km.is_alive())
        except Exception:
            return False

    def execute(
        self, code: str, *, timeout_seconds: float | None = None
    ) -> CellResult:
        if self._closed or self._kc is None:
            raise BenchError("kernel session is closed")
        timeout = (
            float(timeout_seconds)
            if timeout_seconds is not None
            else self._cell_timeout_seconds
        )
        return self._execute_raw(code, timeout_seconds=timeout, store_history=True)

    def _execute_raw(
        self, code: str, *, timeout_seconds: float, store_history: bool
    ) -> CellResult:
        assert self._kc is not None
        msg_id = self._kc.execute(code, store_history=store_history)
        deadline = time.monotonic() + max(0.1, timeout_seconds)

        stdout_parts: list[str] = []
        stderr_parts: list[str] = []
        text_results: list[str] = []
        images: list[str] = []
        error: str | None = None
        error_name: str | None = None
        execution_count = 0
        stdout_bytes = 0
        stderr_bytes = 0

        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self._kill_on_timeout()
                return CellResult(
                    stdout="".join(stdout_parts),
                    stderr="".join(stderr_parts),
                    error=f"TimeoutError: cell execution exceeded {timeout_seconds:.1f}s",
                    error_name="TimeoutError",
                    text_results=text_results,
                    images=images,
                    execution_count=execution_count,
                    success=False,
                )
            try:
                msg = self._kc.get_iopub_msg(timeout=min(remaining, 0.25))
            except queue.Empty:
                continue
            except Exception as exc:
                return CellResult(
                    stdout="".join(stdout_parts),
                    stderr="".join(stderr_parts),
                    error=f"KernelError: {exc}",
                    error_name="KernelError",
                    text_results=text_results,
                    images=images,
                    execution_count=execution_count,
                    success=False,
                )

            parent_id = (msg.get("parent_header") or {}).get("msg_id")
            if parent_id != msg_id:
                continue

            msg_type = msg.get("msg_type")
            content = msg.get("content") or {}

            if msg_type == "execute_input":
                ec = content.get("execution_count")
                if isinstance(ec, int):
                    execution_count = ec
            elif msg_type == "stream":
                name = content.get("name")
                text = str(content.get("text") or "")
                if name == "stdout":
                    if stdout_bytes < self._max_output_bytes:
                        chunk = text[: self._max_output_bytes - stdout_bytes]
                        stdout_parts.append(chunk)
                        stdout_bytes += len(chunk.encode("utf-8", errors="replace"))
                elif name == "stderr":
                    if stderr_bytes < self._max_output_bytes:
                        chunk = text[: self._max_output_bytes - stderr_bytes]
                        stderr_parts.append(chunk)
                        stderr_bytes += len(chunk.encode("utf-8", errors="replace"))
            elif msg_type in ("execute_result", "display_data"):
                ec = content.get("execution_count")
                if isinstance(ec, int):
                    execution_count = ec
                data = content.get("data") or {}
                if isinstance(data, dict):
                    png = data.get("image/png")
                    if isinstance(png, str) and png:
                        images.append(png)
                    plain = data.get("text/plain")
                    if isinstance(plain, str) and plain and not png:
                        text_results.append(plain[: self._max_output_bytes])
            elif msg_type == "error":
                error_name = str(content.get("ename") or "Error")
                evalue = str(content.get("evalue") or "")
                tb = content.get("traceback") or []
                tb_str = "\n".join(str(line) for line in tb) if isinstance(tb, list) else str(tb)
                error = f"{error_name}: {evalue}\n{tb_str}".strip()
            elif msg_type == "status" and content.get("execution_state") == "idle":
                break

        # Best-effort drain of shell reply to pick up execution_count if omitted on iopub
        try:
            reply = self._kc.get_shell_msg(timeout=1.0)
            if (reply.get("parent_header") or {}).get("msg_id") == msg_id:
                rc = (reply.get("content") or {}).get("execution_count")
                if isinstance(rc, int) and execution_count == 0:
                    execution_count = rc
        except Exception:
            pass

        return CellResult(
            stdout="".join(stdout_parts),
            stderr="".join(stderr_parts),
            error=error,
            error_name=error_name,
            text_results=text_results,
            images=images,
            execution_count=execution_count,
            success=error is None,
        )

    def _kill_on_timeout(self) -> None:
        if self._pgid is not None:
            _kill_pgid(self._pgid)
        self.shutdown()

    def shutdown(self) -> None:
        self._closed = True
        if self._kc is not None:
            try:
                self._kc.stop_channels()
            except Exception:
                pass
            self._kc = None
        if self._km is not None:
            try:
                self._km.shutdown_kernel(now=True)
            except Exception:
                pass
            self._km = None
        if self._pgid is not None:
            _kill_pgid(self._pgid)
            if self._tracked_pgids is not None:
                self._tracked_pgids.discard(self._pgid)
            self._pgid = None
        if self._runtime_dir is not None and self._runtime_dir.exists():
            shutil.rmtree(self._runtime_dir, ignore_errors=True)
            self._runtime_dir = None


class LocalSubprocessKernelSession:
    """Bounded stateful Python subprocess kernel fallback for minimal non-notebook venvs.

    Runs a persistent child Python interpreter in its own process group with
    ``_shell_exec``'s scrubbed env, rlimits, optional ``run_as_user`` privilege drop,
    hard per-cell wall-clock timeout, and unconditional ``os.killpg`` cleanup.
    """

    backend: str = "subprocess_python"

    def __init__(
        self,
        workspace_dir: Path,
        *,
        cell_timeout_seconds: float = DEFAULT_CELL_TIMEOUT_SECONDS,
        run_as_user: str | None = None,
        tracked_pgids: set[int] | None = None,
        max_output_bytes: int = MAX_TOOL_OUTPUT_BYTES,
    ) -> None:
        self._workspace_dir = Path(workspace_dir).resolve()
        self._cell_timeout_seconds = float(cell_timeout_seconds)
        self._run_as_user = run_as_user
        self._tracked_pgids = tracked_pgids
        self._max_output_bytes = int(max_output_bytes)

        self._proc: subprocess.Popen[bytes] | None = None
        self._pgid: int | None = None
        self._req_w: int | None = None
        self._resp_r: int | None = None
        self._resp_buf = bytearray()
        self._closed = False
        self._start()

    def _start(self) -> None:
        req_r, req_w = os.pipe()
        resp_r, resp_w = os.pipe()
        popen_extra = _popen_user_kwargs(self._run_as_user)
        cpu_budget = max(
            DEFAULT_KERNEL_CPU_BUDGET_SECONDS, self._cell_timeout_seconds * 10.0
        )
        try:
            proc = subprocess.Popen(
                [
                    sys.executable,
                    "-u",
                    "-c",
                    _SUBPROCESS_KERNEL_WORKER,
                    str(req_r),
                    str(resp_w),
                    str(self._max_output_bytes),
                ],
                cwd=str(self._workspace_dir),
                env=_scrubbed_env(self._workspace_dir),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
                preexec_fn=_make_rlimit_preexec(cpu_budget),
                pass_fds=(req_r, resp_w),
                **popen_extra,
            )
        except Exception:
            for fd in (req_r, req_w, resp_r, resp_w):
                try:
                    os.close(fd)
                except OSError:
                    pass
            raise
        finally:
            for fd in (req_r, resp_w):
                try:
                    os.close(fd)
                except OSError:
                    pass

        self._proc = proc
        self._pgid = proc.pid
        self._req_w = req_w
        self._resp_r = resp_r
        if self._tracked_pgids is not None:
            self._tracked_pgids.add(proc.pid)

    @property
    def is_alive(self) -> bool:
        return (
            not self._closed
            and self._proc is not None
            and self._proc.poll() is None
        )

    def execute(
        self, code: str, *, timeout_seconds: float | None = None
    ) -> CellResult:
        if not self.is_alive or self._req_w is None or self._resp_r is None:
            raise BenchError("kernel session is not alive")
        timeout = (
            float(timeout_seconds)
            if timeout_seconds is not None
            else self._cell_timeout_seconds
        )
        req_bytes = (json.dumps({"op": "exec", "code": code}) + "\n").encode("utf-8")
        try:
            written = 0
            while written < len(req_bytes):
                n = os.write(self._req_w, req_bytes[written:])
                if n <= 0:
                    raise OSError("short write to kernel request pipe")
                written += n
        except OSError as exc:
            self.shutdown()
            return CellResult(
                error=f"KernelError: failed to send cell to kernel: {exc}",
                error_name="KernelError",
                success=False,
            )

        deadline = time.monotonic() + max(0.1, timeout)
        while True:
            nl_idx = self._resp_buf.find(b"\n")
            if nl_idx != -1:
                raw_line = bytes(self._resp_buf[:nl_idx])
                del self._resp_buf[: nl_idx + 1]
                data = json.loads(raw_line.decode("utf-8", errors="replace"))
                return CellResult(
                    stdout=str(data.get("stdout") or ""),
                    stderr=str(data.get("stderr") or ""),
                    error=data.get("error"),
                    error_name=data.get("error_name"),
                    text_results=list(data.get("text_results") or []),
                    images=list(data.get("images") or []),
                    execution_count=int(data.get("execution_count") or 0),
                    success=bool(data.get("success", False)),
                )

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self.shutdown()
                return CellResult(
                    error=f"TimeoutError: cell execution exceeded {timeout:.1f}s",
                    error_name="TimeoutError",
                    success=False,
                )

            ready, _, _ = select.select([self._resp_r], [], [], min(remaining, 0.25))
            if not ready:
                if self._proc is not None and self._proc.poll() is not None:
                    self.shutdown()
                    return CellResult(
                        error="KernelError: kernel process terminated unexpectedly",
                        error_name="KernelError",
                        success=False,
                    )
                continue
            chunk = os.read(self._resp_r, 65536)
            if not chunk:
                self.shutdown()
                return CellResult(
                    error="KernelError: kernel closed response channel unexpectedly",
                    error_name="KernelError",
                    success=False,
                )
            self._resp_buf.extend(chunk)

    def shutdown(self) -> None:
        self._closed = True
        if self._req_w is not None:
            try:
                os.write(self._req_w, b'{"op":"shutdown"}\n')
            except OSError:
                pass
            try:
                os.close(self._req_w)
            except OSError:
                pass
            self._req_w = None
        if self._resp_r is not None:
            try:
                os.close(self._resp_r)
            except OSError:
                pass
            self._resp_r = None
        if self._pgid is not None:
            _kill_pgid(self._pgid)
            if self._tracked_pgids is not None:
                self._tracked_pgids.discard(self._pgid)
            self._pgid = None
        if self._proc is not None:
            try:
                self._proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                self._proc.kill()
                try:
                    self._proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    pass
            self._proc = None


def create_kernel_session(
    workspace_dir: Path,
    *,
    cell_timeout_seconds: float = DEFAULT_CELL_TIMEOUT_SECONDS,
    run_as_user: str | None = None,
    tracked_pgids: set[int] | None = None,
    require_ipykernel: bool = False,
    prefer_ipykernel: bool = True,
) -> KernelSession:
    """Create and start an in-sandbox stateful Python kernel session.

    Uses ``IpykernelSession`` (via ``jupyter_client.KernelManager``) whenever
    ``ipykernel`` and ``jupyter_client`` are installed and ``prefer_ipykernel`` is
    True. When absent:
    - raises :class:`BenchError` if ``require_ipykernel=True`` (hosted mode),
    - otherwise falls back cleanly to :class:`LocalSubprocessKernelSession`.
    """
    if prefer_ipykernel and is_ipykernel_available():
        return IpykernelSession(
            workspace_dir,
            cell_timeout_seconds=cell_timeout_seconds,
            run_as_user=run_as_user,
            tracked_pgids=tracked_pgids,
        )
    if require_ipykernel:
        raise BenchError(
            "ipykernel and jupyter_client>=8 are required when require_ipykernel=True; "
            "install the 'notebook' extra"
        )
    return LocalSubprocessKernelSession(
        workspace_dir,
        cell_timeout_seconds=cell_timeout_seconds,
        run_as_user=run_as_user,
        tracked_pgids=tracked_pgids,
    )


__all__ = [
    "DEFAULT_CELL_TIMEOUT_SECONDS",
    "DEFAULT_KERNEL_CPU_BUDGET_SECONDS",
    "DEFAULT_KERNEL_STARTUP_TIMEOUT_SECONDS",
    "MATPLOTLIB_SETUP_CODE",
    "IpykernelSession",
    "KernelSession",
    "LocalSubprocessKernelSession",
    "create_kernel_session",
    "is_ipykernel_available",
]
