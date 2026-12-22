"""Unmodified Path B CLI harness driver (OpenCode, Claude Code, Codex CLI, Mini-SWE-Agent).

Runs pinned CLI binaries inside an E2B sandbox against a per-trial :class:`PolicyRelay` under
per-user isolation (``svc-agent-<slot>``) with private ``0o700`` HOME/TMPDIR, read-only ``0o444``
CLI configuration files owned by ``svc-control``, strict call/time limits, cgroup termination,
and per-slot temporary file cleanup.
"""

from __future__ import annotations

import json
import logging
import os
import pwd
import queue
import selectors
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from . import containment
from .job import CliHarnessPlan
from .policy_relay import (
    CallLimits,
    PolicyRelay,
    RelayCall,
    is_trainer_failure,
    strip_non_policy_llm_env,
)
from .privilege import IsolationMode, isolation_mode

logger = logging.getLogger(__name__)

CLI_HARNESSES_MANIFEST_PATH = Path("/opt/alk/cli-harnesses.json")
MAX_CLI_SLOTS = 8
DEFAULT_GRACE_SECONDS = 5.0
MAX_NATIVE_LOG_STREAM_BYTES = 512 * 1024
_CLEANUP_TMP_DIRS: tuple[Path, ...] = (
    Path("/tmp"),
    Path("/var/tmp"),
    Path("/dev/shm"),
)


@dataclass(frozen=True)
class Launch:
    """Inputs needed by a :class:`HarnessSpec` to construct its command line, env, and configs."""

    prompt: str
    workspace_dir: Path
    home_dir: Path
    tmp_dir: Path
    config_dir: Path
    relay_env: Mapping[str, str]
    relay_url: str
    relay_root_url: str
    relay_token: str
    model: str
    max_calls: int
    timeout_seconds: int
    context_tokens: int
    binary: Path


@dataclass(frozen=True)
class LaunchPlan:
    """Complete launch specification for one pinned CLI invocation.

    Tokens MUST ride ``env``, never ``argv`` (``/proc/<pid>/cmdline`` is readable by other users).
    Files in ``files`` are written as ``svc-control``-owned mode ``0o444`` (S9).
    """

    argv: tuple[str, ...]
    env: dict[str, str]
    stdin: str | None = None
    files: dict[Path, str] = field(default_factory=dict)


@dataclass(frozen=True)
class HarnessSpec:
    name: str
    version: str
    binary: Path
    launch: Callable[[Launch], LaunchPlan]


@dataclass(frozen=True)
class HarnessRun:
    """Trusted summary returned by :class:`CliHarnessDriver` to ``dispatch_benchmark_world_trial``."""

    harness: str
    version: str
    stop_reason: Literal["completed", "call_limit", "timeout", "exited_nonzero"]
    exit_code: int | None
    policy_calls: int
    policy_attempted_calls: int
    tool_calls: int
    dropped_tools: tuple[str, ...]
    messages: tuple[str, ...]
    transcript_artifact: str | None = None
    turns_used: int = 0
    failure_code: str | None = None
    failure_domain: str | None = None
    retryable: bool = False
    duration_ms: int = 0
    transcript: tuple[dict[str, Any], ...] = ()
    native_log: str | None = None
    grader_user: str | None = None
    error_message: str | None = None


class HarnessStartError(RuntimeError):
    """Raised when a pinned CLI binary is missing, version-mismatched, or fails to launch."""

    def __init__(self, message: str, *, code: str = "harness_start_failed") -> None:
        super().__init__(message)
        self.code = code


def _base_cli_env(launch: Launch) -> dict[str, str]:
    """Minimal scrubbed base environment for a CLI subprocess."""
    env: dict[str, str] = {
        "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "HOME": str(launch.home_dir),
        "TMPDIR": str(launch.tmp_dir),
        "TMP": str(launch.tmp_dir),
        "TEMP": str(launch.tmp_dir),
        "XDG_CONFIG_HOME": str(launch.config_dir),
        "XDG_CACHE_HOME": str(launch.home_dir / ".cache"),
        "XDG_DATA_HOME": str(launch.home_dir / ".local" / "share"),
    }
    return strip_non_policy_llm_env(env)


def _launch_claude_code(launch: Launch) -> LaunchPlan:
    env = _base_cli_env(launch)
    env.update(
        {
            # D9: Anthropic SDK appends /v1/messages, so base URL has NO /v1 suffix.
            "ANTHROPIC_BASE_URL": launch.relay_root_url,
            "ANTHROPIC_AUTH_TOKEN": launch.relay_token,
            "ANTHROPIC_API_KEY": launch.relay_token,
            "DISABLE_AUTO_COMPACT": "1",
            "CLAUDE_CODE_MAX_CONTEXT_TOKENS": str(launch.context_tokens),
            "CLAUDE_CODE_DISABLE_TERMINAL_TITLE": "1",
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            "DISABLE_AUTOUPDATER": "1",
            "CLAUDE_CODE_ATTRIBUTION_HEADER": "0",
        }
    )
    argv = (
        str(launch.binary),
        "--print",
        "--verbose",
        "--output-format=stream-json",
        "--max-turns",
        str(launch.max_calls),
        "--tools",
        "Bash,Read,Edit,Write,Glob,Grep",
        "--disallowedTools",
        "WebSearch,WebFetch",
        "--model",
        launch.model,
    )
    return LaunchPlan(argv=argv, env=env, stdin=launch.prompt)


def _launch_codex(launch: Launch) -> LaunchPlan:
    codex_home = launch.config_dir / "codex"
    config_path = codex_home / "config.toml"
    compact_limit = launch.context_tokens * 10
    config_toml = (
        f'model = {json.dumps(launch.model)}\n'
        'model_provider = "fi_relay"\n'
        f"model_context_window = {launch.context_tokens}\n"
        f"model_auto_compact_token_limit = {compact_limit}\n"
        'web_search = "disabled"\n'
        "check_for_update_on_startup = false\n\n"
        "[model_providers.fi_relay]\n"
        'name = "fi_relay"\n'
        f'base_url = {json.dumps(launch.relay_url)}\n'
        'env_key = "OPENAI_API_KEY"\n'
        'wire_api = "responses"\n'
        "supports_websockets = false\n\n"
        "[features]\n"
        "multi_agent = false\n\n"
        "[analytics]\n"
        "enabled = false\n"
    )
    env = _base_cli_env(launch)
    env.update(
        {
            "OPENAI_API_KEY": launch.relay_token,
            "OPENAI_BASE_URL": launch.relay_url,
            "CODEX_HOME": str(codex_home),
        }
    )
    argv = (
        str(launch.binary),
        "exec",
        "--json",
        "--skip-git-repo-check",
        "-",
    )
    return LaunchPlan(
        argv=argv,
        env=env,
        stdin=launch.prompt,
        files={config_path: config_toml},
    )


def _launch_opencode(launch: Launch) -> LaunchPlan:
    config_path = launch.config_dir / "opencode.json"
    config_obj = {
        "provider": {
            "fi_relay": {
                "npm": "@ai-sdk/openai-compatible",
                "options": {
                    "baseURL": launch.relay_url,
                    "apiKey": "{env:OPENAI_API_KEY}",
                },
                "models": {
                    launch.model: {
                        "limit": {
                            "context": launch.context_tokens,
                            "output": 4096,
                        }
                    }
                },
            }
        },
        "model": f"fi_relay/{launch.model}",
        "agent": {"build": {"steps": launch.max_calls}},
        "compaction": {"auto": False},
        "permission": {"webfetch": "deny", "websearch": "deny"},
    }
    env = _base_cli_env(launch)
    env.update(
        {
            "OPENAI_API_KEY": launch.relay_token,
            "OPENAI_BASE_URL": launch.relay_url,
            "OPENCODE_CONFIG": str(config_path),
            "OPENCODE_DISABLE_AUTOUPDATE": "1",
            "OPENCODE_DISABLE_MODELS_FETCH": "1",
            "OPENCODE_DISABLE_LSP_DOWNLOAD": "1",
            "OPENCODE_DISABLE_SHARE": "1",
            "OPENCODE_DISABLE_PROJECT_CONFIG": "1",
        }
    )
    argv = (
        str(launch.binary),
        "run",
        "--format",
        "json",
        "--title",
        "alk-trial",
    )
    return LaunchPlan(
        argv=argv,
        env=env,
        stdin=launch.prompt,
        files={config_path: json.dumps(config_obj, indent=2, sort_keys=True) + "\n"},
    )


def _launch_mini_swe_agent(launch: Launch) -> LaunchPlan:
    config_path = launch.config_dir / "mini.yaml"
    mini_yaml = (
        "model:\n"
        f'  model_name: {json.dumps(f"openai/{launch.model}")}\n'
        "  model_kwargs:\n"
        f'    api_base: {json.dumps(launch.relay_url)}\n'
        "agent:\n"
        f"  step_limit: {launch.max_calls}\n"
    )
    env = _base_cli_env(launch)
    env.update(
        {
            "OPENAI_API_KEY": launch.relay_token,
            "OPENAI_BASE_URL": launch.relay_url,
            "LITELLM_LOCAL_MODEL_COST_MAP": "True",
            "MSWEA_COST_TRACKING": "ignore_errors",
        }
    )
    argv = (
        str(launch.binary),
        "--yolo",
        "--exit-immediately",
        "-c",
        str(config_path),
        "--task",
        launch.prompt,
    )
    return LaunchPlan(
        argv=argv,
        env=env,
        stdin=None,
        files={config_path: mini_yaml},
    )


HARNESSES: dict[str, HarnessSpec] = {
    "claude-code": HarnessSpec(
        name="claude-code",
        version="2.1.270",
        binary=Path("/opt/cli-harnesses/claude-code/bin/claude"),
        launch=_launch_claude_code,
    ),
    "codex": HarnessSpec(
        name="codex",
        version="0.154.0",
        binary=Path("/opt/cli-harnesses/codex/bin/codex"),
        launch=_launch_codex,
    ),
    "opencode": HarnessSpec(
        name="opencode",
        version="1.18.31",
        binary=Path("/opt/cli-harnesses/opencode/bin/opencode"),
        launch=_launch_opencode,
    ),
    "mini-swe-agent": HarnessSpec(
        name="mini-swe-agent",
        version="2.4.6",
        binary=Path("/opt/cli-harnesses/mini-swe-agent/bin/mini-swe-agent"),
        launch=_launch_mini_swe_agent,
    ),
}


def verify_harness_manifest(
    spec: HarnessSpec,
    *,
    manifest_path: Path = CLI_HARNESSES_MANIFEST_PATH,
    check_binary_exists: bool = True,
) -> Path:
    """Verify that ``manifest_path`` pins the exact expected version of ``spec`` and resolve binary.

    Refuses to run on missing manifest, missing entry, version mismatch, or missing binary (§9.2).
    """
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise HarnessStartError(
            f"CLI harness manifest unreadable at {manifest_path}: {exc}"
        ) from exc
    if not isinstance(raw, Mapping):
        raise HarnessStartError(
            f"CLI harness manifest at {manifest_path} must be a JSON object"
        )
    entry = raw.get(spec.name)
    if entry is None:
        raise HarnessStartError(
            f"CLI harness {spec.name!r} is missing from {manifest_path}"
        )
    if isinstance(entry, str):
        installed_version = entry
        binary_path = spec.binary
    elif isinstance(entry, Mapping):
        installed_version = str(entry.get("version") or "")
        binary_path = (
            Path(str(entry["binary"])) if entry.get("binary") else spec.binary
        )
    else:
        raise HarnessStartError(
            f"CLI harness {spec.name!r} entry in {manifest_path} is malformed"
        )
    if installed_version != spec.version:
        raise HarnessStartError(
            f"CLI harness {spec.name!r} version mismatch: installed {installed_version!r}, "
            f"expected {spec.version!r}"
        )
    if check_binary_exists and not binary_path.is_file():
        raise HarnessStartError(
            f"CLI harness {spec.name!r} binary missing at {binary_path}"
        )
    return binary_path


def cleanup_slot_temp_files(
    uid: int,
    *,
    directories: Sequence[Path] = _CLEANUP_TMP_DIRS,
) -> int:
    """Remove files/directories owned by ``uid`` under shared temp dirs (S6).

    Never follows symlinks; swallows individual permission/race errors after logging.
    """
    removed = 0
    for base in directories:
        try:
            if not base.is_dir():
                continue
            entries = list(os.scandir(base))
        except OSError:
            continue
        for entry in entries:
            try:
                st = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if st.st_uid != uid:
                continue
            target = Path(entry.path)
            try:
                if entry.is_dir(follow_symlinks=False):
                    shutil.rmtree(target, ignore_errors=False)
                else:
                    target.unlink(missing_ok=True)
                removed += 1
            except OSError as exc:
                logger.debug("cleanup_slot_temp_files: failed removing %s: %s", target, exc)
    return removed


def classify_harness_outcome(
    *,
    exit_code: int | None,
    hit_call_limit: bool,
    hit_timeout: bool,
    policy_calls: int,
    policy_attempted_calls: int,
    ledger: Sequence[RelayCall],
    start_error: str | None = None,
) -> tuple[
    Literal["completed", "call_limit", "timeout", "exited_nonzero"],
    str | None,
    str | None,
    bool,
]:
    """Map raw CLI execution state + relay ledger to ``(stop_reason, failure_code, failure_domain, retryable)``.

    Implements every row of Track B §6.5:
    - Binary missing / version mismatch / spawn failure -> ``harness_start_failed`` (environment)
    - Killed by an unexpected signal (not our limit/timeout) -> ``harness_crashed`` (infrastructure, retryable)
    - Calls attempted, none returned 2xx -> ``trainer_policy_unreachable`` (trainer)
    - Last call failed on trainer's side and CLI exited non-zero -> ``trainer_policy_unreachable`` (trainer)
    - Exited non-zero before any call -> ``harness_start_failed`` (environment)
    - Exited 0 with 0 calls -> ``completed`` (graded with policy_calls=0 -> null reward ``policy_not_called``)
    - Hit limit/timeout/exited_nonzero after >=1 2xx call (no trainer failure) -> grade workspace!
    """
    if start_error is not None:
        return "exited_nonzero", "harness_start_failed", "environment", False

    # Unexpected signal (negative returncode in POSIX subprocess) when we did NOT kill it.
    if (
        exit_code is not None
        and exit_code < 0
        and not hit_call_limit
        and not hit_timeout
    ):
        return "exited_nonzero", "harness_crashed", "infrastructure", True

    if policy_attempted_calls > 0 and policy_calls == 0:
        return (
            "timeout" if hit_timeout else ("call_limit" if hit_call_limit else "exited_nonzero"),
            "trainer_policy_unreachable",
            "trainer",
            False,
        )

    last_call = ledger[-1] if ledger else None
    if (
        not hit_call_limit
        and not hit_timeout
        and exit_code not in (None, 0)
        and last_call is not None
        and is_trainer_failure(last_call.status)
    ):
        return "exited_nonzero", "trainer_policy_unreachable", "trainer", False

    if policy_calls == 0 and policy_attempted_calls == 0:
        if hit_timeout:
            return "timeout", None, None, False
        if exit_code not in (None, 0):
            return "exited_nonzero", "harness_start_failed", "environment", False
        return "completed", None, None, False

    # At least one 2xx call succeeded and no trainer/start/crash fault occurred -> grade workspace!
    if hit_call_limit:
        return "call_limit", None, None, False
    if hit_timeout:
        return "timeout", None, None, False
    if exit_code not in (None, 0):
        return "exited_nonzero", None, None, False
    return "completed", None, None, False


def _extract_prompt_from_observation(observation: Mapping[str, Any] | None) -> str:
    if not isinstance(observation, Mapping):
        return ""
    for key in ("instruction", "prompt", "problem_statement", "task_description", "description"):
        val = observation.get(key)
        if isinstance(val, str) and val.strip():
            return val
    return json.dumps(dict(observation), ensure_ascii=False)


def _terminate_process_and_leaf(
    proc: subprocess.Popen[Any],
    leaf: Any,
    *,
    grace_seconds: float,
) -> int | None:
    """Wait ``grace_seconds`` for graceful exit, then kill the cgroup leaf / process group (S8)."""
    deadline = time.monotonic() + max(0.0, grace_seconds)
    while proc.poll() is None and time.monotonic() < deadline:
        time.sleep(0.05)

    if leaf is not None:
        try:
            leaf.close()
        except Exception:
            logger.warning("cli_harness: cgroup leaf close failed", exc_info=True)

    if proc.poll() is None:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            try:
                proc.kill()
            except OSError:
                pass
        try:
            proc.wait(timeout=5.0)
        except subprocess.TimeoutExpired:
            pass
    return proc.poll()


def _chown_if_per_user(path: Path, user: str | None) -> None:
    if user is None or isolation_mode() is not IsolationMode.PER_USER:
        return
    try:
        pw = pwd.getpwnam(user)
    except KeyError:
        return
    if os.geteuid() == pw.pw_uid and os.getegid() == pw.pw_gid:
        return
    for dirpath, dirnames, filenames in os.walk(path, followlinks=False):
        dp = Path(dirpath)
        os.lchown(dp, pw.pw_uid, pw.pw_gid)
        for name in dirnames:
            os.lchown(dp / name, pw.pw_uid, pw.pw_gid)
        for name in filenames:
            os.lchown(dp / name, pw.pw_uid, pw.pw_gid)
    os.lchown(path, pw.pw_uid, pw.pw_gid)


def _chown_dir_only_if_per_user(path: Path, user: str | None) -> None:
    """Chown a single directory (non-recursively) under per-user isolation.

    Used for ``CODEX_HOME`` so ``svc-agent-N`` can write session files in the
    directory while read-only ``0o444`` config files inside it stay owned by
    ``svc-control``.
    """
    if user is None or isolation_mode() is not IsolationMode.PER_USER:
        return
    try:
        pw = pwd.getpwnam(user)
    except KeyError:
        return
    if os.geteuid() == pw.pw_uid and os.getegid() == pw.pw_gid:
        return
    os.lchown(path, pw.pw_uid, pw.pw_gid)


def _append_tail_bounded(buf: bytearray, chunk: bytes, max_bytes: int) -> None:
    """Append ``chunk`` into ``buf`` retaining at most the last ``max_bytes`` bytes (tail ring)."""
    if max_bytes <= 0 or not chunk:
        return
    if len(chunk) >= max_bytes:
        buf[:] = chunk[-max_bytes:]
        return
    buf.extend(chunk)
    overflow = len(buf) - max_bytes
    if overflow > 0:
        del buf[:overflow]


def _drain_stream_bounded(
    stream: Any,
    buf: bytearray,
    max_bytes: int,
    stop_event: threading.Event | None = None,
) -> None:
    """Continuously drain ``stream`` into ``buf`` keeping the last ``max_bytes`` (bounded tail).

    Uses unbuffered ``os.read(fd, 65536)`` gated by ``selectors.DefaultSelector`` (no
    ``FD_SETSIZE`` 1024 cap) so partial writes are captured immediately and reader threads
    exit promptly when ``stop_event`` is set even if a detached grandchild holds the pipe
    write end open.
    """
    if stream is None:
        return
    fd: int | None = None
    fileno_fn = getattr(stream, "fileno", None)
    if callable(fileno_fn):
        try:
            raw_fd = fileno_fn()
            if isinstance(raw_fd, int) and raw_fd >= 0:
                fd = raw_fd
        except (OSError, ValueError):
            fd = None
    try:
        if fd is not None:
            with selectors.DefaultSelector() as selector:
                selector.register(fd, selectors.EVENT_READ)
                while True:
                    stopping = stop_event is not None and stop_event.is_set()
                    timeout = 0.0 if stopping else 0.1
                    ready = selector.select(timeout=timeout)
                    if not ready:
                        if stopping:
                            break
                        continue
                    chunk = os.read(fd, 65536)
                    if not chunk:
                        break
                    _append_tail_bounded(buf, chunk, max_bytes)
        else:
            while True:
                chunk = stream.read(65536)
                if not chunk:
                    break
                _append_tail_bounded(buf, chunk, max_bytes)
    except (OSError, ValueError) as exc:
        logger.debug("cli_harness: stream read failed: %s", exc)
    finally:
        try:
            stream.close()
        except OSError as exc:
            logger.debug("cli_harness: stream close failed: %s", exc)


class CliHarnessDriver:
    """Drives pinned CLI harnesses on coding benchmark tasks through per-trial PolicyRelay v2."""

    def __init__(
        self,
        plan: CliHarnessPlan,
        *,
        open_relay: Callable[..., PolicyRelay],
        work_directory: Path,
        parallelism: int = 1,
        served_model: str | None = None,
        manifest_path: Path = CLI_HARNESSES_MANIFEST_PATH,
        harnesses: Mapping[str, HarnessSpec] | None = None,
        popen_fn: Callable[..., tuple[subprocess.Popen[Any], Any]] | None = None,
        grace_seconds: float = DEFAULT_GRACE_SECONDS,
        check_binary_exists: bool = True,
    ) -> None:
        self.plan = plan
        self._open_relay = open_relay
        self._work_directory = Path(work_directory)
        self._served_model = served_model or "policy"
        self._manifest_path = Path(manifest_path)
        self._harnesses = dict(harnesses) if harnesses is not None else dict(HARNESSES)
        self._popen_fn = popen_fn or containment.popen
        self._grace_seconds = float(grace_seconds)
        self._check_binary_exists = bool(check_binary_exists)
        slot_count = min(max(1, int(parallelism)), MAX_CLI_SLOTS)
        self._slots: queue.Queue[int] = queue.Queue()
        for slot in range(slot_count):
            self._slots.put(slot)

    def _resolve_harness_name(self, scenario: Any) -> str:
        task_key = str(
            getattr(scenario, "source_scenario_key", None)
            or getattr(scenario, "scenario_key", "")
        )
        trial_index = getattr(scenario, "trial_index", None)
        if not isinstance(trial_index, int) or trial_index < 1:
            # Parse "#trial=N" or default to 1
            raw_key = str(getattr(scenario, "scenario_key", ""))
            if "#trial=" in raw_key:
                try:
                    trial_index = int(raw_key.rsplit("#trial=", 1)[-1])
                except ValueError:
                    trial_index = 1
            else:
                trial_index = 1
        if task_key in self.plan.assignments:
            return self.plan.harness_for(task_key, trial_index)
        raw_key = str(getattr(scenario, "scenario_key", ""))
        if raw_key in self.plan.assignments:
            return self.plan.harness_for(raw_key, trial_index)
        raise HarnessStartError(
            f"no CLI harness assignment found for scenario {task_key!r} (trial {trial_index})"
        )

    def for_attempt(self, scenario: Any, attempt_id: str) -> Callable[..., HarnessRun]:
        """Bind this driver to a specific ``(scenario, attempt_id)`` trial."""
        episode_id = str(
            getattr(scenario, "call_execution_id", None)
            or getattr(scenario, "scenario_id", None)
            or getattr(scenario, "scenario_key", "episode")
        )

        def _drive(
            facade: Any = None,
            observation: Mapping[str, Any] | None = None,
            *,
            workspace_dir: Path | None = None,
            leased_runtime: Any = None,
            **_extra: Any,
        ) -> HarnessRun:
            del facade, leased_runtime
            return self.run_trial(
                scenario=scenario,
                episode_id=episode_id,
                attempt_id=attempt_id,
                observation=observation,
                workspace_dir=workspace_dir,
            )

        return _drive

    def run_trial(
        self,
        *,
        scenario: Any,
        episode_id: str,
        attempt_id: str,
        observation: Mapping[str, Any] | None,
        workspace_dir: Path | None,
    ) -> HarnessRun:
        t0 = time.monotonic()
        slot = self._slots.get()
        agent_user = f"svc-agent-{slot}"
        grader_user = f"svc-tools-{slot}"
        use_per_user = isolation_mode() is IsolationMode.PER_USER
        trial_root: Path | None = None
        relay: PolicyRelay | None = None
        try:
            trial_root = Path(
                tempfile.mkdtemp(
                    prefix=f"cli_trial_s{slot}_",
                    dir=str(self._work_directory) if self._work_directory.is_dir() else None,
                )
            )
            # P1-6: 0o711 lets svc-agent-N traverse into chowned home/tmp/config subdirs
            # while keeping directory listing of trial_root (and 0o600 call_file) private.
            os.chmod(trial_root, 0o711)

            harness_name = "unknown"
            spec: HarnessSpec | None = None
            try:
                harness_name = self._resolve_harness_name(scenario)
                spec = self._harnesses.get(harness_name)
                if spec is None:
                    raise HarnessStartError(f"unknown CLI harness {harness_name!r}")
                binary_path = verify_harness_manifest(
                    spec,
                    manifest_path=self._manifest_path,
                    check_binary_exists=self._check_binary_exists,
                )
            except HarnessStartError as exc:
                duration_ms = max(0, int((time.monotonic() - t0) * 1000))
                return HarnessRun(
                    harness=harness_name,
                    version=spec.version if spec is not None else "",
                    stop_reason="exited_nonzero",
                    exit_code=None,
                    policy_calls=0,
                    policy_attempted_calls=0,
                    tool_calls=0,
                    dropped_tools=(),
                    messages=(),
                    turns_used=0,
                    failure_code="harness_start_failed",
                    failure_domain="environment",
                    retryable=False,
                    duration_ms=duration_ms,
                    grader_user=grader_user if use_per_user else None,
                    error_message=str(exc),
                )

            home_dir = trial_root / "home"
            tmp_dir = trial_root / "tmp"
            config_dir = trial_root / "config"
            home_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            tmp_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            config_dir.mkdir(mode=0o755, parents=True, exist_ok=True)
            os.chmod(home_dir, 0o700)
            os.chmod(tmp_dir, 0o700)
            os.chmod(config_dir, 0o755)

            call_file = trial_root / "call_execution_id"
            call_file.write_text(f"{episode_id}\n{attempt_id}\n", encoding="utf-8")
            os.chmod(call_file, 0o600)

            deadline = time.monotonic() + float(self.plan.timeout_seconds)
            limits = CallLimits(max_calls=self.plan.max_calls, deadline=deadline)
            relay = self._open_relay(call_file, limits, translate_responses=True)

            eff_workspace = workspace_dir or (trial_root / "workspace")
            eff_workspace.mkdir(parents=True, exist_ok=True)

            relay_env = relay.cli_environment()
            prompt = _extract_prompt_from_observation(observation)
            launch_ctx = Launch(
                prompt=prompt,
                workspace_dir=eff_workspace,
                home_dir=home_dir,
                tmp_dir=tmp_dir,
                config_dir=config_dir,
                relay_env=relay_env,
                relay_url=relay.url,
                relay_root_url=relay.root_url,
                relay_token=relay_env["OPENAI_API_KEY"],
                model=self._served_model,
                max_calls=self.plan.max_calls,
                timeout_seconds=self.plan.timeout_seconds,
                context_tokens=self.plan.context_tokens,
                binary=binary_path,
            )
            plan = spec.launch(launch_ctx)

            # S9: CLI config files are owned by svc-control and mode 0o444 (read-only to agent)
            # inside 0o755 directories so svc-agent-N can read them.
            for cfg_path, cfg_text in plan.files.items():
                cfg_path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
                os.chmod(cfg_path.parent, 0o755)
                cfg_path.write_text(cfg_text, encoding="utf-8")
                os.chmod(cfg_path, 0o444)

            if use_per_user:
                _chown_if_per_user(home_dir, agent_user)
                _chown_if_per_user(tmp_dir, agent_user)
                _chown_if_per_user(eff_workspace, agent_user)
                raw_codex_home = plan.env.get("CODEX_HOME")
                if raw_codex_home:
                    codex_home_path = Path(raw_codex_home)
                    codex_home_path.mkdir(mode=0o755, parents=True, exist_ok=True)
                    os.chmod(codex_home_path, 0o755)
                    # Chown CODEX_HOME directory itself so Codex can write session/log files,
                    # while keeping config.toml inside it owned by svc-control (0o444).
                    _chown_dir_only_if_per_user(codex_home_path, agent_user)

            popen_kwargs: dict[str, Any] = {
                "cwd": str(eff_workspace),
                "env": dict(plan.env),
                "stdin": subprocess.PIPE if plan.stdin is not None else subprocess.DEVNULL,
                "stdout": subprocess.PIPE,
                "stderr": subprocess.PIPE,
                "start_new_session": True,
            }
            if use_per_user:
                from .process_runtime import _as_declared_user

                popen_kwargs["user"] = agent_user
                popen_kwargs = _as_declared_user(popen_kwargs)

            start_error: str | None = None
            exit_code: int | None = None
            hit_call_limit = False
            hit_timeout = False
            native_log_parts: list[str] = []

            try:
                proc, leaf = self._popen_fn(plan.argv, **popen_kwargs)
            except OSError as exc:
                start_error = f"failed to spawn {spec.name}: {exc}"
                proc = None
                leaf = None

            if proc is not None:
                # P1-4 / R2-P2-B1: drain stdout and stderr continuously in daemon reader threads
                # using unbuffered os.read into bounded tail buffers so >64 KiB stream-json output
                # never stalls the child, final result events stay intact, and detached children
                # cannot hang reader threads.
                stdout_buf = bytearray()
                stderr_buf = bytearray()
                stop_drain = threading.Event()
                out_thread = threading.Thread(
                    target=_drain_stream_bounded,
                    args=(proc.stdout, stdout_buf, MAX_NATIVE_LOG_STREAM_BYTES, stop_drain),
                    daemon=True,
                )
                err_thread = threading.Thread(
                    target=_drain_stream_bounded,
                    args=(proc.stderr, stderr_buf, MAX_NATIVE_LOG_STREAM_BYTES, stop_drain),
                    daemon=True,
                )
                out_thread.start()
                err_thread.start()

                if plan.stdin is not None and proc.stdin is not None:
                    try:
                        proc.stdin.write(plan.stdin.encode("utf-8"))
                        proc.stdin.close()
                    except OSError:
                        pass
                try:
                    while proc.poll() is None:
                        if relay.deadline_exceeded.is_set() or time.monotonic() >= deadline:
                            hit_timeout = True
                            exit_code = _terminate_process_and_leaf(
                                proc, leaf, grace_seconds=self._grace_seconds
                            )
                            break
                        if relay.exhausted.is_set():
                            hit_call_limit = True
                            exit_code = _terminate_process_and_leaf(
                                proc, leaf, grace_seconds=self._grace_seconds
                            )
                            break
                        time.sleep(0.05)
                    else:
                        exit_code = proc.returncode
                finally:
                    # S8: ALWAYS close the cgroup leaf before workspace ownership moves to grader!
                    if leaf is not None:
                        try:
                            leaf.close()
                        except Exception:
                            logger.debug("cli_harness: cgroup leaf close failed on exit", exc_info=True)
                    stop_drain.set()
                    out_thread.join(timeout=2.0)
                    err_thread.join(timeout=2.0)
                    for buf in (stdout_buf, stderr_buf):
                        if buf:
                            native_log_parts.append(buf.decode("utf-8", errors="replace"))

            # S7: count calls and tool calls exclusively from the relay's trusted view.
            policy_calls = relay.calls(episode_id, attempt_id)
            policy_attempted = relay.attempted_calls(episode_id, attempt_id)
            ledger = relay.ledger(episode_id, attempt_id)
            trusted_tool_calls = sum(entry.tool_calls for entry in ledger if entry.complete)
            dropped_tools = tuple(
                dict.fromkeys(
                    tool for entry in ledger for tool in entry.dropped_tools
                )
            )
            transcript = tuple(relay.transcript(episode_id, attempt_id))
            assistant_messages = tuple(
                str(m.get("content") or "")
                for m in transcript
                if m.get("role") == "assistant" and m.get("content")
            )

            stop_reason, failure_code, failure_domain, retryable = classify_harness_outcome(
                exit_code=exit_code,
                hit_call_limit=hit_call_limit,
                hit_timeout=hit_timeout,
                policy_calls=policy_calls,
                policy_attempted_calls=policy_attempted,
                ledger=ledger,
                start_error=start_error,
            )

            if use_per_user:
                _chown_if_per_user(eff_workspace, grader_user)

            duration_ms = max(0, int((time.monotonic() - t0) * 1000))
            return HarnessRun(
                harness=spec.name,
                version=spec.version,
                stop_reason=stop_reason,
                exit_code=exit_code,
                policy_calls=policy_calls,
                policy_attempted_calls=policy_attempted,
                tool_calls=trusted_tool_calls,
                dropped_tools=dropped_tools,
                messages=assistant_messages,
                turns_used=policy_calls,
                failure_code=failure_code,
                failure_domain=failure_domain,
                retryable=retryable,
                duration_ms=duration_ms,
                transcript=transcript,
                native_log="\n".join(native_log_parts) if native_log_parts else None,
                grader_user=grader_user if use_per_user else None,
                error_message=start_error,
            )
        finally:
            if relay is not None:
                try:
                    relay.close()
                except Exception:
                    logger.debug("cli_harness: relay close failed", exc_info=True)
            if use_per_user:
                try:
                    slot_uid = pwd.getpwnam(agent_user).pw_uid
                    cleanup_slot_temp_files(slot_uid)
                except KeyError:
                    pass
            if trial_root is not None:
                shutil.rmtree(trial_root, ignore_errors=True)
            self._slots.put(slot)


__all__ = [
    "CLI_HARNESSES_MANIFEST_PATH",
    "DEFAULT_GRACE_SECONDS",
    "HARNESSES",
    "MAX_CLI_SLOTS",
    "CliHarnessDriver",
    "HarnessRun",
    "HarnessSpec",
    "HarnessStartError",
    "Launch",
    "LaunchPlan",
    "classify_harness_outcome",
    "cleanup_slot_temp_files",
    "verify_harness_manifest",
]
