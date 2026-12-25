"""Stateful in-sandbox Jupyter notebook benchmark runner (``NotebookCellsRunner``).

Port of FineEnvs ``00-environments-101/envs/jupyter`` (Apache-2.0) onto ALK's
multi-archetype benchmark runner protocol.

Architecture & security invariants:
- INV-2: Expected outputs live exclusively in the held-out verifier archive
  (``suite_release.tar.gz``) and are never written to ``environment_release.tar.gz``,
  exposed in agent-visible prompts/metadata, or returned in verdicts/``world_state``.
- INV-6: Executes Python inside a local in-sandbox kernel (``ipykernel`` via
  ``jupyter_client.KernelManager`` when installed, or a bounded subprocess Python
  kernel fallback in minimal non-notebook dev venvs). NEVER imports or creates
  nested remote sandboxes.
- Shell commands run through ``_shell_exec._run_subprocess_bounded`` with a
  scrubbed environment, POSIX rlimits, streaming output caps, process-group
  SIGKILL cleanup, and optional ``ALK_BENCH_AGENT_USER`` privilege drop.
- Supports both upstream's baseline ``literal`` substring grader (default) and
  a sealed-side ``normalized`` grader (whitespace/container normalization and
  ``1e-9`` numeric tolerance), recording ``grader_mode`` and ``max_turns`` in
  both the sealed manifest and ``world_state``.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import re
import shutil
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from ...harness.terminal_verdict import Status
from .._errors import BenchError
from ..runner_protocol import (
    VERIFICATION_MODE_BUNDLED_SUITE,
    BenchmarkTaskSpec,
    EpisodeStepResult,
    build_trusted_verdict,
    register_benchmark_runner,
)
from ..tau_world_sealing import (
    _attach_world_checksums,
    _load_scenarios_from_roots,
    _resolve_unpacked_release_dirs,
    _verify_sealed_release_integrity,
    _write_reproducible_tar_gz,
    safe_task_slug,
)
from ..world_observation import WorldObservation
from ._notebook.kernel import (
    DEFAULT_CELL_TIMEOUT_SECONDS,
    KernelSession,
    create_kernel_session,
)
from ._notebook.state import (
    CellResult,
    NotebookTracker,
    format_cell_result_for_llm,
)
from ._notebook.tasks import (
    DEFAULT_GRADER_MODE,
    DEFAULT_MAX_TURNS,
    VALID_GRADER_MODES,
    NotebookTask,
    get_bundled_notebook_tasks,
    load_notebook_task_answers,
)
from ._shell_exec import (
    _chown_tree,
    _kill_pgid,
    _resolve_configured_agent_user,
    _run_subprocess_bounded,
    _scrubbed_env,
)

RUNNER_KIND_NOTEBOOK_CELLS = "notebook_cells"
WORLD_RUNTIME_NOTEBOOK_CELLS = "notebook_cells_world"
GRADER_KIND_NOTEBOOK_OUTPUT = "notebook_output_verifier"
NORMALIZED_NUMERIC_TOLERANCE = 1e-9

_PURE_NUMBER_RE = re.compile(r"^[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?$")
_LEADING_ZERO_INT_RE = re.compile(r"^[+-]?0\d+$")
_NUMERIC_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_.])[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?(?![A-Za-z0-9_.])"
)
_WHITESPACE_RE = re.compile(r"\s+")
_COMMA_SPACE_RE = re.compile(r"\s*,\s*")
_OPEN_BRACKET_RE = re.compile(r"([\[\(\{])\s+")
_CLOSE_BRACKET_RE = re.compile(r"\s+([\]\)\}])")
_COLON_SPACE_RE = re.compile(r"\s*:\s*")

_VERIFIER_ONLY_KEYS: frozenset[str] = frozenset(
    {
        "expected_output",
        "expected_sha256",
        "expected_answer",
        "expected_verdict",
        "known_failure",
    }
)


def _try_parse_pure_number(text: str) -> float | None:
    stripped = text.strip()
    if not stripped or not _PURE_NUMBER_RE.match(stripped):
        return None
    if _LEADING_ZERO_INT_RE.match(stripped):
        return None
    try:
        val = float(stripped)
    except ValueError:
        return None
    return val if math.isfinite(val) else None


def _normalize_text(text: str) -> str:
    collapsed = _WHITESPACE_RE.sub(" ", text).strip()
    collapsed = _COMMA_SPACE_RE.sub(", ", collapsed)
    collapsed = _OPEN_BRACKET_RE.sub(r"\1", collapsed)
    collapsed = _CLOSE_BRACKET_RE.sub(r"\1", collapsed)
    collapsed = _COLON_SPACE_RE.sub(": ", collapsed)
    return collapsed


def grade_notebook_output(
    expected: str,
    actual: str,
    *,
    mode: str = DEFAULT_GRADER_MODE,
    numeric_tol: float = NORMALIZED_NUMERIC_TOLERANCE,
) -> tuple[bool, str]:
    """Grade notebook output against expected value using ``literal`` or ``normalized`` mode.

    - ``literal`` (upstream baseline): ``expected.strip() in actual.strip()``.
    - ``normalized``: collapses whitespace/container spacing and compares pure numeric
      expected outputs against numeric tokens in ``actual`` within ``numeric_tol`` (1e-9).
    """
    resolved_mode = str(mode or DEFAULT_GRADER_MODE).strip()
    if resolved_mode not in VALID_GRADER_MODES:
        raise BenchError(
            f"invalid grader_mode {mode!r}; expected one of {sorted(VALID_GRADER_MODES)}"
        )

    exp = str(expected or "").strip()
    act = str(actual or "").strip()
    if not exp:
        return False, "empty expected output"
    if not act:
        return False, "empty agent output"

    if resolved_mode == "literal":
        if exp in act:
            return True, "literal substring match"
        return False, "expected output not found (literal)"

    # Normalized mode (hardened against answer spraying — P2-H)
    exp_norm = _normalize_text(exp)
    act_norm = _normalize_text(act)
    max_norm_len = max(128, 4 * len(exp_norm))
    if len(act_norm) > max_norm_len:
        return (
            False,
            f"candidate output length ({len(act_norm)}) exceeds normalized cap ({max_norm_len})",
        )

    exp_num = _try_parse_pure_number(exp)
    if exp_num is not None:
        act_whole = _try_parse_pure_number(act)
        if act_whole is not None:
            if abs(act_whole - exp_num) <= numeric_tol:
                return True, "normalized numeric match"
            return False, "numeric output outside tolerance (normalized)"
        matches = list(_NUMERIC_TOKEN_RE.finditer(act_norm))
        if len(matches) == 1:
            tok_val = _try_parse_pure_number(matches[0].group(0))
            if tok_val is not None and abs(tok_val - exp_num) <= numeric_tol:
                return True, "normalized numeric token match"
        elif len(matches) > 1:
            return (
                False,
                "multiple numeric tokens in candidate output (normalized rejects spraying)",
            )
        return False, "expected numeric output not found within tolerance (normalized)"

    if act_norm == exp_norm:
        return True, "normalized exact text match"

    # Accept short prefixed answers (e.g. "Sorted: [1, 2, 3]" or "The answer is quick")
    # with strict token boundaries and end-anchor so multi-answer spraying fails.
    lead_boundary = r"(?<![A-Za-z0-9_])" if re.match(r"^[A-Za-z0-9_]", exp_norm) else ""
    trail_boundary = r"(?![A-Za-z0-9_])" if re.search(r"[A-Za-z0-9_]$", exp_norm) else ""
    anchored_re = re.compile(
        rf"(?:^|(?i:(?:answer|result|output|sorted|value|column)\s*[:=]\s*|\bis\s+))"
        rf"{lead_boundary}{re.escape(exp_norm)}{trail_boundary}(?:\s*[.!?]?)?\Z"
    )
    if anchored_re.search(act_norm):
        return True, "normalized anchored token match"
    return False, "expected output not found (normalized)"


def _notebook_tools_schema() -> list[dict[str, Any]]:
    """Return the exact 5 upstream Jupyter Agent tool schemas."""
    return [
        {
            "type": "function",
            "function": {
                "name": "add_and_execute_code_cell",
                "description": (
                    "Execute Python code in the stateful Jupyter notebook. "
                    "Variables, imports, and side-effects persist between calls within "
                    "the same episode. Use this as the primary tool for all computation."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "code": {
                            "type": "string",
                            "description": "Python code to execute. Can span multiple lines.",
                        }
                    },
                    "required": ["code"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "edit_and_execute_current_cell",
                "description": (
                    "Replace the last code cell with new code and re-execute it. "
                    "Use this to fix errors in the previous cell instead of creating a "
                    "new cell. This keeps the notebook clean."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "code": {
                            "type": "string",
                            "description": "Replacement Python code for the current cell.",
                        }
                    },
                    "required": ["code"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "execute_shell_command",
                "description": (
                    "Run a shell command inside the sandbox. Useful for package "
                    "installation, file system inspection, or running scripts."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "command": {
                            "type": "string",
                            "description": "Shell command string to execute.",
                        }
                    },
                    "required": ["command"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "get_notebook_state",
                "description": (
                    "Return a compact summary of executed cells and their outputs."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "include_images": {
                            "type": "boolean",
                            "default": False,
                            "description": (
                                "If True, include base64-encoded PNG image data inline. "
                                "If False (default), only note that images were generated."
                            ),
                        }
                    },
                    "required": [],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "final_answer",
                "description": (
                    "Submit your final answer to the question. Call this when you have "
                    "computed the answer and are ready to submit. This ends the current task."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "answer": {
                            "type": "string",
                            "description": "Your final answer as a string.",
                        }
                    },
                    "required": ["answer"],
                },
            },
        },
    ]


class NotebookCellsEpisode:
    """Stateful single-task Jupyter notebook episode."""

    def __init__(self, runner: NotebookCellsRunner, task: BenchmarkTaskSpec) -> None:
        self._runner = runner
        self.task = task
        self._closed = False
        self._reset_payload = runner._reset_for_episode(task.task_id)

    def get_prompt(self) -> str:
        return str(self._reset_payload.get("prompt") or "")

    def list_tools(self) -> list[dict[str, Any]]:
        return self._runner.list_tools(self.task)

    def call_tool(
        self, name: str, arguments: Mapping[str, Any] | None = None
    ) -> EpisodeStepResult:
        if self._closed:
            raise BenchError("cannot call tool on a closed notebook episode")
        return self._runner.step(name, arguments or {})

    def step(
        self, name: str, arguments: Mapping[str, Any] | None = None
    ) -> EpisodeStepResult:
        """Alias for :meth:`call_tool`."""
        return self.call_tool(name, arguments)

    def grade(self) -> dict[str, Any]:
        return self._runner.grade_trial(
            self._runner.finalize(), task_id=self.task.task_id
        )

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self._runner._release_episode()


class NotebookCellsRunner:
    """In-sandbox Jupyter notebook benchmark runner implementing ``BenchmarkRunnerProtocol``."""

    runner_kind: str = RUNNER_KIND_NOTEBOOK_CELLS
    world_runtime: str = WORLD_RUNTIME_NOTEBOOK_CELLS

    def __init__(
        self,
        benchmark_id: str = "jupyter_agent",
        *,
        upstream_revision: str = "fineenvs-00-environments-101-v1",
        max_turns: int | None = None,
        grader_mode: str = DEFAULT_GRADER_MODE,
        cell_timeout_seconds: float = DEFAULT_CELL_TIMEOUT_SECONDS,
        require_ipykernel: bool = False,
        prefer_ipykernel: bool = True,
        answers_path: str | Path | None = None,
        _tasks: Sequence[NotebookTask] | None = None,
        _agent_tasks: Mapping[str, Mapping[str, Any]] | None = None,
        _world_inits: Mapping[str, Mapping[str, Any] | None] | None = None,
        _verifier_tasks: Mapping[str, Mapping[str, Any]] | None = None,
        _source_mode: str = "bundled_reference_suite",
        _verification_mode: str = VERIFICATION_MODE_BUNDLED_SUITE,
        _temp_dir: tempfile.TemporaryDirectory[str] | None = None,
    ) -> None:
        if grader_mode not in VALID_GRADER_MODES:
            raise BenchError(
                f"invalid grader_mode {grader_mode!r}; expected one of {sorted(VALID_GRADER_MODES)}"
            )
        self.benchmark_id = str(benchmark_id)
        self.domain = "jupyter"
        self.grader_kind = GRADER_KIND_NOTEBOOK_OUTPUT
        self.upstream_revision = str(upstream_revision)
        self.source_mode = str(_source_mode)
        self.verification_mode = str(_verification_mode)
        self.grader_mode = str(grader_mode)
        self._max_turns = int(max_turns) if max_turns is not None else DEFAULT_MAX_TURNS
        self._cell_timeout_seconds = float(cell_timeout_seconds)
        self._require_ipykernel = bool(require_ipykernel)
        self._prefer_ipykernel = bool(prefer_ipykernel)
        self._answers_path: Path | None = (
            Path(answers_path).expanduser().resolve()
            if answers_path is not None
            else None
        )
        self._temp_dir = _temp_dir

        self._agent_user, self._agent_uid, self._agent_gid = (
            _resolve_configured_agent_user()
        )

        self._agent_tasks: dict[str, dict[str, Any]] = {}
        self._world_inits: dict[str, dict[str, Any]] = {}
        self._verifier_tasks: dict[str, dict[str, Any]] = {}

        if _agent_tasks is not None:
            for k, v in _agent_tasks.items():
                self._agent_tasks[str(k)] = copy.deepcopy(dict(v))
            for k, v in (_world_inits or {}).items():
                if isinstance(v, Mapping):
                    self._world_inits[str(k)] = copy.deepcopy(dict(v))
            for k, v in (_verifier_tasks or {}).items():
                self._verifier_tasks[str(k)] = copy.deepcopy(dict(v))
        else:
            explicit_answers = (
                load_notebook_task_answers(self._answers_path)
                if self._answers_path is not None
                else None
            )
            task_defs = (
                list(_tasks)
                if _tasks is not None
                else list(
                    get_bundled_notebook_tasks(
                        grader_mode=self.grader_mode,
                        max_turns=self._max_turns,
                        answers=explicit_answers,
                    )
                )
            )
            for td in task_defs:
                self._agent_tasks[td.task_id] = td.to_agent_visible_dict(
                    self.benchmark_id
                )
                self._world_inits[td.task_id] = {
                    "grader_mode": td.grader_mode,
                    "max_turns": int(td.max_turns),
                }
                if td.expected_output is not None:
                    self._verifier_tasks[td.task_id] = td.to_verifier_dict()

        self.source_digest = self._compute_digest()
        self.fixture_digest = self.source_digest

        self._episode_active = False
        self._current_task_id: str | None = None
        self._current_max_turns = self._max_turns
        self._turns_used = 0
        self._error_count = 0
        self._terminated = False
        self._submitted_answer: str | None = None
        self._last_output = ""
        self._tracker = NotebookTracker()
        self._active_pgids: set[int] = set()
        self._workspace_dir: Path | None = None
        self._kernel: KernelSession | None = None
        self._last_kernel_backend: str = "uninitialized"

    def _compute_digest(self) -> str:
        raw = json.dumps(
            {
                "benchmark_id": self.benchmark_id,
                "grader_mode": self.grader_mode,
                "max_turns": self._max_turns,
                "tasks": sorted(self._agent_tasks.keys()),
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return "sha256:" + hashlib.sha256(raw).hexdigest()

    @property
    def turns_used(self) -> int:
        return self._turns_used

    @property
    def max_turns(self) -> int | None:
        return self._max_turns

    def list_splits(self) -> list[str]:
        splits = sorted(
            {str(t.get("split") or "test") for t in self._agent_tasks.values()}
        )
        return splits or ["test"]

    def available_task_ids(self) -> tuple[str, ...]:
        return tuple(self._agent_tasks.keys())

    def list_tools(
        self, task: BenchmarkTaskSpec | None = None
    ) -> list[dict[str, Any]]:
        _ = task
        return _notebook_tools_schema()

    def _task_spec_for_id(self, task_id: str) -> BenchmarkTaskSpec:
        if task_id not in self._agent_tasks:
            raise BenchError(
                f"unknown task_id {task_id!r} for {self.benchmark_id!r}"
            )
        payload = self._agent_tasks[task_id]
        return BenchmarkTaskSpec(
            task_id=task_id,
            benchmark_id=self.benchmark_id,
            split=str(payload.get("split") or "test"),
            prompt=str(payload.get("prompt") or ""),
            domain=self.domain,
            tools=tuple(self.list_tools()),
            metadata=copy.deepcopy(dict(payload.get("metadata") or {})),
            known_failure=False,
        )

    def list_tasks(self, split: str | None = "test") -> list[BenchmarkTaskSpec]:
        out: list[BenchmarkTaskSpec] = []
        for tid, payload in self._agent_tasks.items():
            t_split = str(payload.get("split") or "test")
            if split is not None and t_split != split:
                continue
            out.append(self._task_spec_for_id(tid))
        return out

    def open_episode(self, task: BenchmarkTaskSpec | str) -> NotebookCellsEpisode:
        if self._episode_active:
            raise BenchError(
                "an episode is already active; close it before opening another"
            )
        spec = (
            task
            if isinstance(task, BenchmarkTaskSpec)
            else self._task_spec_for_id(str(task))
        )
        self._episode_active = True
        try:
            return NotebookCellsEpisode(self, spec)
        except Exception:
            self._episode_active = False
            raise

    def start_episode(self, task: BenchmarkTaskSpec | str) -> NotebookCellsEpisode:
        """Start a new stateful notebook episode for ``task`` (alias for :meth:`open_episode`)."""
        return self.open_episode(task)

    def reset(self, task_id: str) -> dict[str, Any]:
        if self._episode_active:
            raise BenchError("cannot reset runner while an episode is active")
        return self._reset_for_episode(task_id)

    def _teardown_runtime(self) -> None:
        if self._kernel is not None:
            try:
                self._kernel.shutdown()
            finally:
                self._kernel = None
        for pgid in list(self._active_pgids):
            _kill_pgid(pgid)
            self._active_pgids.discard(pgid)
        if self._workspace_dir is not None:
            shutil.rmtree(self._workspace_dir, ignore_errors=True)
            self._workspace_dir = None

    def _reset_for_episode(self, task_id: str) -> dict[str, Any]:
        if task_id not in self._agent_tasks:
            raise BenchError(
                f"unknown task_id {task_id!r} for {self.benchmark_id!r}"
            )
        self._teardown_runtime()

        init = self._world_inits.get(task_id) or {}
        self._current_task_id = task_id
        self._current_max_turns = int(init.get("max_turns") or self._max_turns)
        self._turns_used = 0
        self._error_count = 0
        self._terminated = False
        self._submitted_answer = None
        self._last_output = ""
        self._tracker.reset()

        ws = Path(tempfile.mkdtemp(prefix="alk_nb_ws_")).resolve()
        if self._agent_uid is not None and self._agent_gid is not None:
            _chown_tree(ws, self._agent_uid, self._agent_gid)
        self._workspace_dir = ws

        try:
            self._kernel = create_kernel_session(
                ws,
                cell_timeout_seconds=self._cell_timeout_seconds,
                run_as_user=self._agent_user,
                tracked_pgids=self._active_pgids,
                require_ipykernel=self._require_ipykernel,
                prefer_ipykernel=self._prefer_ipykernel,
            )
            self._last_kernel_backend = self._kernel.backend
        except Exception:
            self._teardown_runtime()
            raise

        agent_task = self._agent_tasks[task_id]
        return {
            "task_id": task_id,
            "benchmark_id": self.benchmark_id,
            "domain": self.domain,
            "prompt": str(agent_task.get("prompt") or ""),
            "max_turns": self._current_max_turns,
            "grader_mode": str(init.get("grader_mode") or self.grader_mode),
            "kernel_backend": self._last_kernel_backend,
            "tools": self.list_tools(),
        }

    def _release_episode(self) -> None:
        self._teardown_runtime()
        self._episode_active = False

    def _ensure_kernel(self) -> KernelSession:
        if self._workspace_dir is None:
            raise BenchError(
                "notebook episode is not initialized; call open_episode() or reset() first"
            )
        if self._kernel is None or not self._kernel.is_alive:
            self._kernel = create_kernel_session(
                self._workspace_dir,
                cell_timeout_seconds=self._cell_timeout_seconds,
                run_as_user=self._agent_user,
                tracked_pgids=self._active_pgids,
                require_ipykernel=self._require_ipykernel,
                prefer_ipykernel=self._prefer_ipykernel,
            )
            self._last_kernel_backend = self._kernel.backend
        return self._kernel

    def step(
        self, name: str, arguments: Mapping[str, Any] | None = None
    ) -> EpisodeStepResult:
        """Execute one of the 5 notebook tools and return an :class:`EpisodeStepResult`."""
        if self._current_task_id is None:
            raise BenchError(
                "runner.open_episode(task_id) or runner.reset(task_id) must be called first"
            )
        args = dict(arguments or {})

        if self._terminated:
            return EpisodeStepResult(
                output="Error: notebook episode is already finished",
                finished=True,
                error=True,
            )

        if name == "add_and_execute_code_cell":
            raw_code = args.get("code")
            if not isinstance(raw_code, str):
                return EpisodeStepResult(
                    output="Error: 'code' must be a string", error=True
                )
            self._turns_used += 1
            kernel = self._ensure_kernel()
            result = kernel.execute(raw_code)
            cell = self._tracker.add_code_cell(raw_code, result)
            text = format_cell_result_for_llm(result)
            self._last_output = text
            if not result.success:
                self._error_count += 1
            if self._turns_used >= self._current_max_turns:
                self._terminated = True
            return EpisodeStepResult(
                output=text,
                finished=self._terminated,
                error=not result.success,
                metadata={
                    "cell_id": cell.cell_id,
                    "execution_count": cell.execution_count,
                    "has_image": cell.has_image,
                    "turns_used": self._turns_used,
                },
            )

        if name == "edit_and_execute_current_cell":
            raw_code = args.get("code")
            if not isinstance(raw_code, str):
                return EpisodeStepResult(
                    output="Error: 'code' must be a string", error=True
                )
            self._turns_used += 1
            kernel = self._ensure_kernel()
            result = kernel.execute(raw_code)
            cell = self._tracker.update_last_code_cell(raw_code, result)
            text = format_cell_result_for_llm(result)
            self._last_output = text
            if not result.success:
                self._error_count += 1
            if self._turns_used >= self._current_max_turns:
                self._terminated = True
            return EpisodeStepResult(
                output=text,
                finished=self._terminated,
                error=not result.success,
                metadata={
                    "cell_id": cell.cell_id,
                    "execution_count": cell.execution_count,
                    "has_image": cell.has_image,
                    "turns_used": self._turns_used,
                },
            )

        if name == "execute_shell_command":
            raw_cmd = args.get("command")
            if not isinstance(raw_cmd, str) or not raw_cmd.strip():
                return EpisodeStepResult(
                    output="Error: 'command' must be a non-empty string", error=True
                )
            if self._workspace_dir is None:
                raise BenchError("notebook episode workspace is not initialized")
            self._turns_used += 1
            rc, out, err, timed_out = _run_subprocess_bounded(
                ["/bin/sh", "-c", raw_cmd],
                cwd=self._workspace_dir,
                env=_scrubbed_env(self._workspace_dir),
                timeout_seconds=self._cell_timeout_seconds,
                tracked_pgids=self._active_pgids,
                run_as_user=self._agent_user,
            )
            error_str: str | None = None
            error_name: str | None = None
            success = True
            if timed_out:
                error_name = "TimeoutError"
                error_str = (
                    f"TimeoutError: shell command exceeded "
                    f"{self._cell_timeout_seconds:.1f}s"
                )
                success = False
            elif rc != 0:
                error_name = "ShellCommandError"
                suffix = f"\n{err.strip()}" if err.strip() else ""
                error_str = f"ShellCommandError: command exited with code {rc}{suffix}"
                success = False

            result = CellResult(
                stdout=out,
                stderr=err,
                error=error_str,
                error_name=error_name,
                execution_count=self._tracker.execution_count + 1,
                success=success,
            )
            cell = self._tracker.add_shell_cell(raw_cmd, result)
            text = format_cell_result_for_llm(result)
            self._last_output = text
            if not success:
                self._error_count += 1
            if self._turns_used >= self._current_max_turns:
                self._terminated = True
            return EpisodeStepResult(
                output=text,
                finished=self._terminated,
                error=not success,
                metadata={
                    "cell_id": cell.cell_id,
                    "execution_count": cell.execution_count,
                    "returncode": rc,
                    "timed_out": timed_out,
                    "turns_used": self._turns_used,
                },
            )

        if name == "get_notebook_state":
            include_images = bool(args.get("include_images", False))
            self._turns_used += 1
            summary = self._tracker.get_state_summary(include_images=include_images)
            if self._turns_used >= self._current_max_turns:
                self._terminated = True
            return EpisodeStepResult(
                output=summary,
                finished=self._terminated,
                error=False,
                metadata={
                    "cell_count": len(self._tracker.cells),
                    "include_images": include_images,
                    "turns_used": self._turns_used,
                },
            )

        if name == "final_answer":
            raw_answer = args.get("answer")
            if raw_answer is None:
                return EpisodeStepResult(
                    output="Error: 'answer' is required", error=True
                )
            answer_str = str(raw_answer)
            self._turns_used += 1
            self._submitted_answer = answer_str
            self._terminated = True
            return EpisodeStepResult(
                output=f"Answer submitted: {answer_str}",
                finished=True,
                error=False,
                metadata={"turns_used": self._turns_used},
            )

        return EpisodeStepResult(output=f"Error: unknown tool {name!r}", error=True)

    def call_tool(
        self, tool_name: str, arguments: Mapping[str, Any] | None = None
    ) -> dict[str, Any]:
        step_res = self.step(tool_name, arguments or {})
        return {
            "tool_name": tool_name,
            "result": step_res.output,
            "error": step_res.error,
            "done": step_res.finished,
            "turns_used": self._turns_used,
            "max_turns": self._current_max_turns,
        }

    def finalize(self) -> dict[str, Any]:
        return {
            "task_id": self._current_task_id,
            "submitted_answer": self._submitted_answer,
            "last_output": self._last_output,
            "cells": [cell.to_dict() for cell in self._tracker.cells],
            "error_count": self._error_count,
            "turns_used": self._turns_used,
            "max_turns": self._current_max_turns,
            "kernel_backend": self._last_kernel_backend,
        }

    def grade_trial(
        self,
        raw_artifacts: Mapping[str, Any] | str | None = None,
        verifier_spec: Mapping[str, Any] | None = None,
        *,
        task_id: str | None = None,
    ) -> dict[str, Any]:
        self._terminated = True
        if isinstance(raw_artifacts, str) and task_id is None:
            resolved_tid = raw_artifacts
        else:
            resolved_tid = task_id or self._current_task_id
            if not resolved_tid and isinstance(raw_artifacts, Mapping):
                resolved_tid = str(raw_artifacts.get("task_id") or "")
        if not resolved_tid:
            raise BenchError("grade_trial requires task_id or an active episode")

        vf = (
            dict(verifier_spec)
            if verifier_spec is not None
            else self._verifier_tasks.get(resolved_tid)
        )
        if vf is None:
            raise BenchError(f"held-out verifier for {resolved_tid!r} is not loaded")

        expected_output = str(vf.get("expected_output") or "")
        grader_mode = str(vf.get("grader_mode") or self.grader_mode or DEFAULT_GRADER_MODE)

        if isinstance(raw_artifacts, Mapping):
            submitted_answer = raw_artifacts.get("submitted_answer")
            last_output = str(
                raw_artifacts.get("last_output")
                if "last_output" in raw_artifacts
                else raw_artifacts.get("output") or ""
            )
            cells = list(raw_artifacts.get("cells") or ())
            error_count = int(raw_artifacts.get("error_count") or 0)
            turns_used = int(
                raw_artifacts.get("turns_used")
                if "turns_used" in raw_artifacts
                else self._turns_used
            )
            kernel_backend = str(
                raw_artifacts.get("kernel_backend") or self._last_kernel_backend
            )
        else:
            submitted_answer = self._submitted_answer
            last_output = self._last_output
            cells = [cell.to_dict() for cell in self._tracker.cells]
            error_count = self._error_count
            turns_used = self._turns_used
            kernel_backend = self._last_kernel_backend

        candidate = (
            str(submitted_answer) if submitted_answer is not None else last_output
        )

        scrubbed_cells = [
            {
                "cell_id": str(c.get("cell_id") or ""),
                "cell_type": str(c.get("cell_type") or "code"),
                "code": str(c.get("code") or "")[:500],
                "output": str(c.get("output") or "")[:500],
                "error": str(c["error"])[:500] if c.get("error") else None,
                "execution_count": int(c.get("execution_count") or 0),
                "has_image": bool(c.get("has_image")),
                "image_count": len(c.get("images") or ()),
                "success": bool(c.get("success", True)),
            }
            for c in cells[-20:]
            if isinstance(c, Mapping)
        ]

        episode_payload = {
            "grader_mode": grader_mode,
            "kernel_backend": kernel_backend,
            "cells_executed": len(cells),
            "error_count": error_count,
            "turns_used": turns_used,
            "max_turns": self._current_max_turns,
            "used_final_answer": submitted_answer is not None,
            "submitted_answer": (
                str(submitted_answer)[:500] if submitted_answer is not None else None
            ),
            "last_output": last_output[:1000],
            "cells": scrubbed_cells,
        }

        # INV-1 / P2-D: Missing or empty expected_output in verifier ground truth is an
        # operational/suite error (ungraded / Status.ERRORED, reward=None), NEVER 0.0.
        if not expected_output.strip():
            err_obs = WorldObservation(
                world_runtime=self.world_runtime,
                grader_kind=self.grader_kind,
                raw_verifier={
                    "passed": False,
                    "grader_mode": grader_mode,
                    "failure_code": "missing_expected_output",
                    "status": Status.ERRORED.value,
                    "used_final_answer": submitted_answer is not None,
                },
                episode=episode_payload,
                components={},
            )
            verdict = build_trusted_verdict(
                grader_kind=self.grader_kind,
                benchmark_id=self.benchmark_id,
                upstream_revision=self.upstream_revision,
                task_id=resolved_tid,
                passed=False,
                reward=0.0,
                errored=True,
                grading_status="ungraded",
                world_runtime=self.world_runtime,
                verification_mode=self.verification_mode,
                reason="missing_expected_output: held-out verifier expected_output is missing or empty",
                turns_used=turns_used,
                max_turns=self._current_max_turns,
                details={
                    "passed": False,
                    "status": Status.ERRORED.value,
                    "failure_code": "missing_expected_output",
                    "grader_mode": grader_mode,
                    "cells_executed": len(cells),
                    "error_count": error_count,
                    "used_final_answer": submitted_answer is not None,
                },
                world_state=err_obs.to_dict(),
            )
            verdict["reward"] = None
            verdict["status"] = Status.ERRORED.value
            verdict["failure_code"] = "missing_expected_output"
            return verdict

        passed, match_reason = grade_notebook_output(
            expected_output, candidate, mode=grader_mode
        )

        obs = WorldObservation(
            world_runtime=self.world_runtime,
            grader_kind=self.grader_kind,
            raw_verifier={
                "passed": passed,
                "grader_mode": grader_mode,
                "match_reason": match_reason,
                "used_final_answer": submitted_answer is not None,
            },
            episode=episode_payload,
            components={"passed": 1.0 if passed else 0.0},
        )
        return build_trusted_verdict(
            grader_kind=self.grader_kind,
            benchmark_id=self.benchmark_id,
            upstream_revision=self.upstream_revision,
            task_id=resolved_tid,
            passed=passed,
            reward=1.0 if passed else 0.0,
            grading_status="graded",
            world_runtime=self.world_runtime,
            verification_mode=self.verification_mode,
            reason=match_reason,
            turns_used=turns_used,
            max_turns=self._current_max_turns,
            details={
                "passed": passed,
                "grader_mode": grader_mode,
                "cells_executed": len(cells),
                "error_count": error_count,
                "used_final_answer": submitted_answer is not None,
            },
            world_state=obs.to_dict(),
        )

    def build_sealed_world_files(
        self,
        *,
        selected_task_ids: Sequence[str] | None = None,
        upstream_revision: str | None = None,
        answers_path: str | Path | None = None,
    ) -> tuple[dict[str, bytes], dict[str, bytes]]:
        task_ids = (
            list(selected_task_ids)
            if selected_task_ids is not None
            else list(self._agent_tasks.keys())
        )
        if not task_ids:
            raise BenchError("cannot seal notebook benchmark bundle with zero tasks")
        for tid in task_ids:
            if tid not in self._agent_tasks:
                raise BenchError(
                    f"selected task_id {tid!r} not found in {self.benchmark_id!r}"
                )

        # INV-2 / P1-2: Resolve held-out expected outputs strictly from explicit/seal-time
        # external answers (never embedded in src/), failing closed if any answer is missing.
        resolved_verifiers: dict[str, dict[str, Any]] = {}
        external_answers: dict[str, str] | None = None
        for tid in task_ids:
            existing_vf = self._verifier_tasks.get(tid)
            if (
                existing_vf is not None
                and isinstance(existing_vf.get("expected_output"), str)
                and existing_vf["expected_output"].strip()
            ):
                resolved_verifiers[tid] = copy.deepcopy(existing_vf)
                continue
            if external_answers is None:
                effective_answers_path = (
                    answers_path if answers_path is not None else self._answers_path
                )
                external_answers = load_notebook_task_answers(effective_answers_path)
            expected = external_answers.get(tid)
            if not expected or not expected.strip():
                raise BenchError(
                    f"notebook_answers_missing: no expected_output found for task {tid!r}"
                )
            init = self._world_inits.get(tid) or {}
            resolved_verifiers[tid] = {
                "task_id": tid,
                "expected_output": expected,
                "expected_sha256": hashlib.sha256(
                    expected.strip().encode("utf-8")
                ).hexdigest(),
                "grader_mode": str(init.get("grader_mode") or self.grader_mode),
                "max_turns": int(init.get("max_turns") or self._max_turns),
                "expected_verdict": "pass",
            }

        env_files: dict[str, bytes] = {}
        suite_files: dict[str, bytes] = {}
        env_files["world/tools_schema.json"] = (
            json.dumps(self.list_tools(), indent=2, sort_keys=True) + "\n"
        ).encode("utf-8")
        world_cfg = {
            "world_runtime": self.world_runtime,
            "runner_kind": self.runner_kind,
            "benchmark_id": self.benchmark_id,
            "domain": self.domain,
            "grader_kind": self.grader_kind,
            "grader_mode": self.grader_mode,
            "source_mode": self.source_mode,
            "source_digest": self.source_digest,
            "fixture_digest": self.fixture_digest,
            "verification_mode": self.verification_mode,
            "upstream_revision": upstream_revision or self.upstream_revision,
            "default_max_turns": self._max_turns,
            "max_turns": self._max_turns,
        }
        env_files["world/world_config.json"] = (
            json.dumps(world_cfg, indent=2, sort_keys=True) + "\n"
        ).encode("utf-8")
        _attach_world_checksums(env_files)

        sc_index: dict[str, str] = {}
        vf_index: dict[str, str] = {}
        for tid in task_ids:
            slug = safe_task_slug(tid)
            sc_rel = f"scenarios/{slug}/scenario.json"
            init_rel = f"scenarios/{slug}/world_init.json"
            sc_index[tid] = sc_rel
            # INV-2: ZERO expected_output or verifier keys in env_files!
            agent_payload = {
                k: v
                for k, v in self._agent_tasks[tid].items()
                if k not in _VERIFIER_ONLY_KEYS
            }
            env_files[sc_rel] = (
                json.dumps(agent_payload, indent=2, sort_keys=True) + "\n"
            ).encode("utf-8")
            env_files[init_rel] = (
                json.dumps(
                    {
                        "task_id": tid,
                        "slug": slug,
                        "domain": self.domain,
                        "initial_state": self._world_inits.get(tid) or {},
                    },
                    indent=2,
                    sort_keys=True,
                )
                + "\n"
            ).encode("utf-8")
            vf_rel = f"verifier/scenarios/{slug}.json"
            vf_index[tid] = vf_rel
            suite_files[vf_rel] = (
                json.dumps(resolved_verifiers[tid], indent=2, sort_keys=True) + "\n"
            ).encode("utf-8")

        env_files["scenarios/index.json"] = (
            json.dumps(sc_index, indent=2, sort_keys=True) + "\n"
        ).encode("utf-8")
        suite_files["verifier/index.json"] = (
            json.dumps(vf_index, indent=2, sort_keys=True) + "\n"
        ).encode("utf-8")
        suite_files["user_simulator/index.json"] = b"{}\n"
        return env_files, suite_files

    def seal_release_bundle(
        self,
        output_dir: str | Path,
        *,
        selected_task_ids: Sequence[str] | None = None,
        upstream_revision: str | None = None,
        parity_proof: Mapping[str, Any] | None = None,
        answers_path: str | Path | None = None,
    ) -> dict[str, Any]:
        out = Path(output_dir).expanduser().resolve()
        out.mkdir(parents=True, exist_ok=True)
        env_files, suite_files = self.build_sealed_world_files(
            selected_task_ids=selected_task_ids,
            upstream_revision=upstream_revision,
            answers_path=answers_path,
        )
        manifest = {
            "benchmark_id": self.benchmark_id,
            "world_runtime": self.world_runtime,
            "runner_kind": self.runner_kind,
            "grader_kind": self.grader_kind,
            "grader_mode": self.grader_mode,
            "max_turns": self._max_turns,
            "source_mode": self.source_mode,
            "source_digest": self.source_digest,
            "fixture_digest": self.fixture_digest,
            "verification_mode": self.verification_mode,
            "upstream_revision": upstream_revision or self.upstream_revision,
        }
        rel_bytes = (
            json.dumps(manifest, indent=2, sort_keys=True) + "\n"
        ).encode("utf-8")
        env_tar = out / "environment_release.tar.gz"
        env_digest = _write_reproducible_tar_gz(
            env_tar, {"release.json": rel_bytes, **env_files}
        )
        proofs_bytes = (
            json.dumps(
                {
                    "benchmark_id": self.benchmark_id,
                    "world_runtime": self.world_runtime,
                    "runner_kind": self.runner_kind,
                    "grader_mode": self.grader_mode,
                    "max_turns": self._max_turns,
                    "environment_release_digest": env_digest,
                    "parity_proof": (
                        dict(parity_proof) if parity_proof is not None else None
                    ),
                },
                indent=2,
                sort_keys=True,
            )
            + "\n"
        ).encode("utf-8")
        suite_tar = out / "suite_release.tar.gz"
        suite_digest = _write_reproducible_tar_gz(
            suite_tar,
            {"release.json": rel_bytes, "proofs.json": proofs_bytes, **suite_files},
        )
        return {
            "output_dir": str(out),
            "world_runtime": self.world_runtime,
            "grader_mode": self.grader_mode,
            "max_turns": self._max_turns,
            "environment_release": str(env_tar),
            "environment_release_digest": env_digest,
            "suite_release": str(suite_tar),
            "suite_release_digest": suite_digest,
        }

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
    ) -> NotebookCellsRunner:
        env_root, suite_root, temp_dir = _resolve_unpacked_release_dirs(
            env_archive,
            suite_archive=suite_archive,
            suite_path=suite_path,
            expected_env_digest=expected_env_digest,
        )
        try:
            _verify_sealed_release_integrity(env_root)
            cfg = json.loads(
                (env_root / "world" / "world_config.json").read_text(encoding="utf-8")
            )
            if cfg.get("world_runtime") != WORLD_RUNTIME_NOTEBOOK_CELLS:
                raise BenchError(
                    f"expected world_runtime={WORLD_RUNTIME_NOTEBOOK_CELLS!r}, "
                    f"got {cfg.get('world_runtime')!r}"
                )
            agent_tasks, world_inits, _, verifier_tasks = _load_scenarios_from_roots(
                env_root, suite_root, load_verifier=load_verifier
            )
            resolved_max_turns = (
                max_turns
                if max_turns is not None
                else cfg.get("max_turns", cfg.get("default_max_turns"))
            )
            return cls(
                benchmark_id=str(cfg["benchmark_id"]),
                upstream_revision=str(cfg.get("upstream_revision") or "sealed"),
                max_turns=resolved_max_turns,
                grader_mode=str(cfg.get("grader_mode") or DEFAULT_GRADER_MODE),
                _agent_tasks=agent_tasks,
                _world_inits=world_inits,
                _verifier_tasks=verifier_tasks,
                _source_mode=str(cfg.get("source_mode") or "sealed_release"),
                _verification_mode=str(
                    cfg.get("verification_mode") or VERIFICATION_MODE_BUNDLED_SUITE
                ),
                _temp_dir=temp_dir,
            )
        except Exception:
            if temp_dir is not None:
                temp_dir.cleanup()
            raise

    def run_reference_parity(
        self,
        *,
        runtime_config: Mapping[str, Any] | None = None,
        upstream_runtime_config: Mapping[str, Any] | None = None,
        sample_size: int | None = None,
    ) -> dict[str, Any]:
        _ = runtime_config, upstream_runtime_config
        tids = list(self._agent_tasks.keys())
        if sample_size is not None:
            tids = tids[: max(1, int(sample_size))]
        rows: list[dict[str, Any]] = []
        matched = 0
        for tid in tids:
            vf = self._verifier_tasks.get(tid) or {}
            expected_output = str(vf.get("expected_output") or "")
            expected_verdict = str(vf.get("expected_verdict") or "pass")
            self.reset(tid)
            try:
                self.step(
                    "add_and_execute_code_cell",
                    {"code": f"print({expected_output!r})"},
                )
                self.step("final_answer", {"answer": expected_output})
                verdict = self.grade_trial(self.finalize(), vf, task_id=tid)
            finally:
                self._teardown_runtime()
            actual = "pass" if verdict["passed"] else "fail"
            ok = actual == expected_verdict
            if ok:
                matched += 1
            rows.append(
                {
                    "task": tid,
                    "upstream": expected_verdict,
                    "hosted": actual,
                    "match": ok,
                }
            )
        return {
            "benchmark_id": self.benchmark_id,
            "runner_kind": self.runner_kind,
            "world_runtime": self.world_runtime,
            "rows": rows,
            "matched": matched,
            "total": len(rows),
            "is_matched": bool(rows) and matched == len(rows),
            "passed": bool(rows) and matched == len(rows),
        }

    def close(self) -> None:
        self._teardown_runtime()
        self._episode_active = False
        if self._temp_dir is not None:
            self._temp_dir.cleanup()
            self._temp_dir = None


register_benchmark_runner(
    RUNNER_KIND_NOTEBOOK_CELLS,
    world_runtime=WORLD_RUNTIME_NOTEBOOK_CELLS,
    runner_cls=NotebookCellsRunner,
)

__all__ = [
    "GRADER_KIND_NOTEBOOK_OUTPUT",
    "NORMALIZED_NUMERIC_TOLERANCE",
    "RUNNER_KIND_NOTEBOOK_CELLS",
    "WORLD_RUNTIME_NOTEBOOK_CELLS",
    "NotebookCellsEpisode",
    "NotebookCellsRunner",
    "grade_notebook_output",
]
