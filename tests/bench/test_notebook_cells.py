"""Tests for C4 Jupyter Notebook Agent (``NotebookCellsRunner`` & ``_notebook``).

Covers:
- ``NotebookTracker`` state semantics (add, edit/reuse execution count, shell cells,
  120/300 char truncation with ``↵``, optional inline base64 images).
- All 5 upstream tools end-to-end (``add_and_execute_code_cell``,
  ``edit_and_execute_current_cell``, ``execute_shell_command``,
  ``get_notebook_state``, ``final_answer``) with scrubbed env and wall-clock timeout.
- ``IpykernelSession`` lifecycle & IOPub parsing (mocked ``KernelManager``) plus
  ``require_ipykernel=True`` fail-closed check.
- Both ``literal`` (baseline) and ``normalized`` (whitespace + 1e-9 numeric tolerance)
  graders, with ``grader_mode`` and ``max_turns=10`` recorded in manifest & ``world_state``.
- All 46 upstream tasks (36 train / 10 test), sealed release round-trip, and strict
  INV-2 isolation (zero expected answers in ``environment_release.tar.gz``).
- INV-6 AST scan proving ``e2b_code_interpreter`` is never imported anywhere under
  ``src/fi/alk/bench/runners/``.
"""

from __future__ import annotations

import ast
import json
import os
import queue
import stat
import sys
import tarfile
from pathlib import Path
from typing import Any

import pytest

from fi.alk.bench._errors import BenchError
from fi.alk.bench.runner_protocol import BenchmarkRunnerProtocol
from fi.alk.bench.runners._notebook import (
    DEFAULT_MAX_TURNS,
    JUPYTER_TASKS,
    JUPYTER_TEST_COUNT,
    JUPYTER_TRAIN_COUNT,
    MATPLOTLIB_SETUP_CODE,
    MAX_CELL_ERROR_BYTES,
    MAX_CELL_IMAGES,
    MAX_CELL_TEXT_BYTES,
    MAX_IMAGE_BASE64_BYTES,
    CellResult,
    IpykernelSession,
    NotebookCell,
    NotebookTracker,
    bound_cell_result,
    create_kernel_session,
    default_notebook_answers_path,
    load_notebook_task_answers,
)
from fi.alk.bench.runners._notebook import kernel as nb_kernel_mod
from fi.alk.bench.runners.notebook_cells import (
    RUNNER_KIND_NOTEBOOK_CELLS,
    WORLD_RUNTIME_NOTEBOOK_CELLS,
    NotebookCellsRunner,
    grade_notebook_output,
)

# ---------------------------------------------------------------------------
# 1. NotebookTracker unit tests
# ---------------------------------------------------------------------------


def test_notebook_tracker_cells_edit_reuse_shell_and_truncation() -> None:
    tracker = NotebookTracker()
    assert tracker.get_state_summary() == "No cells executed yet."

    c1 = tracker.add_code_cell(
        "x = 10\ny = 20\nprint(x + y)",
        CellResult(stdout="30\n", execution_count=1, success=True),
    )
    assert isinstance(c1, NotebookCell)
    assert c1.cell_type == "code"
    assert c1.execution_count == 1
    assert c1.output == "30"
    assert c1.error is None
    assert c1.has_image is False
    assert c1.images == []
    assert c1.success is True

    # Failed cell at execution_count=2
    c2_fail = tracker.add_code_cell(
        "1 / 0",
        CellResult(
            error="ZeroDivisionError: division by zero",
            error_name="ZeroDivisionError",
            execution_count=2,
            success=False,
        ),
    )
    assert c2_fail.execution_count == 2
    assert len(tracker.cells) == 2

    # update_last_code_cell pops failed cell and reuses execution_count=2
    c2_fixed = tracker.update_last_code_cell(
        "10 / 2",
        CellResult(stdout="5.0\n", execution_count=2, success=True),
    )
    assert c2_fixed.execution_count == 2
    assert len(tracker.cells) == 2
    assert tracker.cells[-1].code == "10 / 2"
    assert tracker.cells[-1].success is True

    # Shell cell stores "$ {command}"
    c3 = tracker.add_shell_cell(
        "ls -la",
        CellResult(stdout="file.txt\n", execution_count=3, success=True),
    )
    assert c3.cell_type == "shell"
    assert c3.code == "$ ls -la"
    assert c3.execution_count == 3

    # Long code (>120 chars with newlines) & long output (>300 chars) + image
    long_code = "a = 1\n" + ("x" * 200)
    long_out = "o" * 400
    long_err = "e" * 400
    c4 = tracker.add_code_cell(
        long_code,
        CellResult(
            stdout=long_out,
            error=long_err,
            images=["iVBORw0KGgo="],
            execution_count=4,
            success=False,
        ),
    )
    assert c4.has_image is True
    assert c4.images == ["iVBORw0KGgo="]

    summary_no_img = tracker.get_state_summary(max_cells=10, include_images=False)
    assert "[Cell 1] x = 10 ↵ y = 20 ↵ print(x + y)" in summary_no_img
    assert "[Cell 2] 10 / 2" in summary_no_img
    assert "[Cell 3] $ ls -la" in summary_no_img
    # Code preview truncated to 120 chars before newline replacement
    expected_code_preview = long_code[:120].replace("\n", " ↵ ")
    assert f"[Cell 4] {expected_code_preview}" in summary_no_img
    assert "x" * 150 not in summary_no_img
    # Output and error truncated to 300 chars
    assert f"  → {'o' * 300}" in summary_no_img
    assert "o" * 301 not in summary_no_img
    assert f"  ✗ {'e' * 300}" in summary_no_img
    assert "e" * 301 not in summary_no_img
    assert "1 image(s) generated" in summary_no_img
    assert "data:image/png;base64,iVBORw0KGgo=" not in summary_no_img

    summary_with_img = tracker.get_state_summary(max_cells=10, include_images=True)
    assert "[image 1] data:image/png;base64,iVBORw0KGgo=" in summary_with_img

    # max_cells windowing (keep last 10)
    for i in range(12):
        tracker.add_code_cell(
            f"print({i})", CellResult(stdout=f"{i}\n", execution_count=5 + i)
        )
    windowed = tracker.get_state_summary(max_cells=10)
    assert "[Cell 1]" not in windowed
    assert "[Cell 16]" in windowed


# ---------------------------------------------------------------------------
# 2. All 5 tools end-to-end + protocol conformance + scrubbed env + timeout
# ---------------------------------------------------------------------------


def test_five_tools_end_to_end_and_env_scrubbing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ALK_VERIFIER_CANARY_ORDER", "first")
    monkeypatch.setenv("ALK_SECRET_TOKEN", "do-not-leak")

    runner = NotebookCellsRunner(
        benchmark_id="jupyter_agent",
        cell_timeout_seconds=10.0,
        answers_path=default_notebook_answers_path(),
    )
    try:
        assert isinstance(runner, BenchmarkRunnerProtocol)
        assert runner.runner_kind == RUNNER_KIND_NOTEBOOK_CELLS
        assert runner.world_runtime == WORLD_RUNTIME_NOTEBOOK_CELLS
        assert runner.max_turns == 10

        tools = runner.list_tools()
        tool_names = [t["function"]["name"] for t in tools]
        assert tool_names == [
            "add_and_execute_code_cell",
            "edit_and_execute_current_cell",
            "execute_shell_command",
            "get_notebook_state",
            "final_answer",
        ]

        # Open episode on task jupyter-044 ("hello from jupyter" file round-trip)
        ep = runner.start_episode("jupyter-044")
        assert "hello from jupyter" in ep.get_prompt()

        # Tool 1: add_and_execute_code_cell (stateful variable + file write)
        r1 = ep.call_tool(
            "add_and_execute_code_cell",
            {
                "code": (
                    "msg = 'hello from jupyter'\n"
                    "with open('test.txt', 'w', encoding='utf-8') as f:\n"
                    "    f.write(msg)\n"
                    "print('wrote')"
                )
            },
        )
        assert r1.error is False
        assert r1.finished is False
        assert "wrote" in r1.output
        assert r1.metadata["execution_count"] == 1

        # Trigger an intentional error in cell 2, then fix via edit_and_execute_current_cell
        r2_err = ep.call_tool("add_and_execute_code_cell", {"code": "print(undefined_var)"})
        assert r2_err.error is True
        assert "NameError" in r2_err.output
        assert r2_err.metadata["execution_count"] == 2

        # Tool 2: edit_and_execute_current_cell (reuses execution_count=2 and reads persisted variable)
        r2_fix = ep.call_tool(
            "edit_and_execute_current_cell",
            {"code": "print(open('test.txt', encoding='utf-8').read())"},
        )
        assert r2_fix.error is False
        assert r2_fix.output == "hello from jupyter"
        assert r2_fix.metadata["execution_count"] == 2

        # Tool 3: execute_shell_command sees workspace file and has scrubbed env
        r3 = ep.call_tool(
            "execute_shell_command",
            {
                "command": (
                    "cat test.txt && printf '\\nCANARY=%s SECRET=%s\\n' "
                    "\"$ALK_VERIFIER_CANARY_ORDER\" \"$ALK_SECRET_TOKEN\""
                )
            },
        )
        assert r3.error is False
        assert "hello from jupyter" in r3.output
        assert "CANARY= SECRET=" in r3.output
        assert "do-not-leak" not in r3.output
        assert "first" not in r3.output

        # Tool 4: get_notebook_state shows replaced cell 2 (not broken cell) and shell cell 3
        r4 = ep.call_tool("get_notebook_state", {"include_images": False})
        assert r4.error is False
        assert "[Cell 1]" in r4.output
        assert "[Cell 2]" in r4.output
        assert "undefined_var" not in r4.output
        assert "[Cell 3] $ cat test.txt" in r4.output

        # Tool 5: final_answer ends episode
        r5 = ep.call_tool("final_answer", {"answer": "hello from jupyter"})
        assert r5.error is False
        assert r5.finished is True
        assert "Answer submitted: hello from jupyter" in r5.output

        # Further tool calls after completion fail cleanly
        r6 = ep.call_tool("add_and_execute_code_cell", {"code": "print(1)"})
        assert r6.error is True
        assert r6.finished is True

        verdict = ep.grade()
        assert verdict["passed"] is True
        assert verdict["reward"] == 1.0
        assert verdict["grading_status"] == "graded"
        assert verdict["max_turns"] == 10
        ws = verdict["world_state"]
        assert ws["episode"]["grader_mode"] == "literal"
        assert ws["raw_verifier"]["grader_mode"] == "literal"
        assert ws["episode"]["cells_executed"] == 3
        assert ws["episode"]["error_count"] == 1
        assert "expected_output" not in json.dumps(verdict)
        ep.close()
    finally:
        runner.close()


def test_kernel_cell_timeout_kills_process_and_recovers() -> None:
    runner = NotebookCellsRunner(
        benchmark_id="jupyter_agent",
        cell_timeout_seconds=1.0,
        prefer_ipykernel=False,
        answers_path=default_notebook_answers_path(),
    )
    try:
        ep = runner.open_episode("jupyter-037")
        r_timeout = ep.call_tool(
            "add_and_execute_code_cell", {"code": "import time\ntime.sleep(5)"}
        )
        assert r_timeout.error is True
        assert "TimeoutError" in r_timeout.output

        # Next cell cleanly auto-restarts kernel and succeeds
        r_next = ep.call_tool(
            "add_and_execute_code_cell", {"code": "print(sum(range(2, 22, 2)))"}
        )
        assert r_next.error is False
        assert r_next.output == "110"
        verdict = ep.grade()
        assert verdict["passed"] is True
        ep.close()
    finally:
        runner.close()


# ---------------------------------------------------------------------------
# 3. IpykernelSession & require_ipykernel tests
# ---------------------------------------------------------------------------


def test_require_ipykernel_fails_closed_when_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "fi.alk.bench.runners._notebook.kernel.is_ipykernel_available",
        lambda: False,
    )
    with pytest.raises(BenchError, match="require_ipykernel"):
        create_kernel_session(tmp_path, require_ipykernel=True)


def test_ipykernel_session_lifecycle_and_matplotlib_setup(tmp_path: Path) -> None:
    """Verify IpykernelSession runs MATPLOTLIB_SETUP_CODE and parses IOPub streams/images."""
    assert "plt.show = _patched_show" in MATPLOTLIB_SETUP_CODE
    assert "IPython.display" in MATPLOTLIB_SETUP_CODE

    executed_codes: list[tuple[str, bool]] = []
    start_kwargs_captured: dict[str, Any] = {}

    class _FakeKernelClient:
        def __init__(self) -> None:
            self._msg_seq = 0
            self._iopub: list[dict[str, Any]] = []
            self._shell: list[dict[str, Any]] = []
            self.stopped = False

        def start_channels(self) -> None:
            return None

        def wait_for_ready(self, timeout: float = 10.0) -> None:
            _ = timeout

        def execute(self, code: str, *, store_history: bool = True) -> str:
            self._msg_seq += 1
            msg_id = f"msg-{self._msg_seq}"
            executed_codes.append((code, store_history))
            if self._msg_seq == 1:
                # Setup code succeeds silently
                self._iopub.append(
                    {
                        "parent_header": {"msg_id": msg_id},
                        "msg_type": "status",
                        "content": {"execution_state": "idle"},
                    }
                )
            else:
                self._iopub.extend(
                    [
                        {
                            "parent_header": {"msg_id": msg_id},
                            "msg_type": "execute_input",
                            "content": {"execution_count": 1},
                        },
                        {
                            "parent_header": {"msg_id": msg_id},
                            "msg_type": "stream",
                            "content": {"name": "stdout", "text": "plot ready\n"},
                        },
                        {
                            "parent_header": {"msg_id": msg_id},
                            "msg_type": "display_data",
                            "content": {
                                "data": {
                                    "image/png": "iVBORw0KGgoAAAANSUhEUg==",
                                    "text/plain": "<Figure>",
                                }
                            },
                        },
                        {
                            "parent_header": {"msg_id": msg_id},
                            "msg_type": "status",
                            "content": {"execution_state": "idle"},
                        },
                    ]
                )
            self._shell.append(
                {
                    "parent_header": {"msg_id": msg_id},
                    "msg_type": "execute_reply",
                    "content": {"execution_count": 1},
                }
            )
            return msg_id

        def get_iopub_msg(self, timeout: float = 0.25) -> dict[str, Any]:
            _ = timeout
            if not self._iopub:
                raise queue.Empty()
            return self._iopub.pop(0)

        def get_shell_msg(self, timeout: float = 1.0) -> dict[str, Any]:
            _ = timeout
            if not self._shell:
                raise queue.Empty()
            return self._shell.pop(0)

        def stop_channels(self) -> None:
            self.stopped = True

    class _FakeKernelManager:
        def __init__(self, kernel_name: str = "python3") -> None:
            self.kernel_name = kernel_name
            self.kernel = None
            self.alive = False
            self.shutdown_called = False
            self._client = _FakeKernelClient()

        def start_kernel(self, **kwargs: Any) -> None:
            start_kwargs_captured.update(kwargs)
            self.alive = True

        def client(self) -> _FakeKernelClient:
            return self._client

        def is_alive(self) -> bool:
            return self.alive

        def shutdown_kernel(self, now: bool = True) -> None:
            _ = now
            self.alive = False
            self.shutdown_called = True

    ws = tmp_path / "ws"
    ws.mkdir()
    session = IpykernelSession(ws, _kernel_manager_factory=_FakeKernelManager)
    try:
        assert session.backend == "ipykernel"
        assert session.is_alive is True
        assert start_kwargs_captured["start_new_session"] is True
        assert callable(start_kwargs_captured["preexec_fn"])
        assert "ALK_VERIFIER_CANARY_ORDER" not in start_kwargs_captured["env"]
        assert executed_codes[0] == (MATPLOTLIB_SETUP_CODE, False)

        res = session.execute("plt.plot([1, 2]); plt.show(); print('plot ready')")
        assert res.success is True
        assert res.stdout == "plot ready\n"
        assert res.images == ["iVBORw0KGgoAAAANSUhEUg=="]
        assert res.execution_count == 1
    finally:
        session.shutdown()
    assert session.is_alive is False


# ---------------------------------------------------------------------------
# 4. Literal and Normalized Grader tests
# ---------------------------------------------------------------------------


def test_literal_and_normalized_graders() -> None:
    # Literal baseline: exact substring match only
    ok, _ = grade_notebook_output("[1, 2, 3, 4, 5, 6, 7, 8, 9]", "[1, 2, 3, 4, 5, 6, 7, 8, 9]", mode="literal")
    assert ok is True
    ok, _ = grade_notebook_output("[1, 2, 3, 4, 5, 6, 7, 8, 9]", "[1,2,3,4,5,6,7,8,9]", mode="literal")
    assert ok is False
    ok, _ = grade_notebook_output("5.5", "5.4999999999", mode="literal")
    assert ok is False

    # Normalized: collapses whitespace & container punctuation spacing
    ok, _ = grade_notebook_output(
        "[1, 2, 3, 4, 5, 6, 7, 8, 9]",
        "[1,2,3,4,5,6,7,8,9]",
        mode="normalized",
    )
    assert ok is True
    ok, _ = grade_notebook_output(
        "[1, 2, 3, 4, 5, 6, 7, 8, 9]",
        "Sorted: [ 1 ,  2,\n 3, 4, 5, 6, 7, 8, 9 ]",
        mode="normalized",
    )
    assert ok is True

    # Normalized: numeric tolerance 1e-9
    ok, _ = grade_notebook_output("5.5", "5.5000000001", mode="normalized")
    assert ok is True
    ok, _ = grade_notebook_output("5.5", "5.4999999999", mode="normalized")
    assert ok is True
    ok, _ = grade_notebook_output("5.5", "The mean is 5.5000000001", mode="normalized")
    assert ok is True
    ok, _ = grade_notebook_output("5.5", "5.5001", mode="normalized")
    assert ok is False
    ok, _ = grade_notebook_output("14", "140", mode="normalized")
    assert ok is False
    ok, _ = grade_notebook_output("3.0", "3", mode="normalized")
    assert ok is True

    with pytest.raises(BenchError, match="invalid grader_mode"):
        grade_notebook_output("5.5", "5.5", mode="fuzzy")


# ---------------------------------------------------------------------------
# 5. 46 tasks (36 train / 10 test), sealed release round-trip & INV-2
# ---------------------------------------------------------------------------


def test_46_tasks_splits_sealed_release_roundtrip_and_inv2(tmp_path: Path) -> None:
    assert len(JUPYTER_TASKS) == 46
    train_tasks = [t for t in JUPYTER_TASKS if t.split == "train"]
    test_tasks = [t for t in JUPYTER_TASKS if t.split == "test"]
    assert len(train_tasks) == JUPYTER_TRAIN_COUNT == 36
    assert len(test_tasks) == JUPYTER_TEST_COUNT == 10
    assert len({t.task_id for t in JUPYTER_TASKS}) == 46

    runner = NotebookCellsRunner(
        benchmark_id="jupyter_agent",
        grader_mode="normalized",
        max_turns=DEFAULT_MAX_TURNS,
    )
    try:
        assert len(runner.list_tasks(split="train")) == 36
        assert len(runner.list_tasks(split="test")) == 10
        assert runner.list_splits() == ["test", "train"]

        bundle = runner.seal_release_bundle(tmp_path / "sealed_jupyter")
        assert bundle["grader_mode"] == "normalized"
        assert bundle["max_turns"] == 10

        env_tar = Path(bundle["environment_release"])
        suite_tar = Path(bundle["suite_release"])
        assert env_tar.is_file()
        assert suite_tar.is_file()

        # INV-2: Inspect every member of environment_release.tar.gz!
        # Expected outputs and verifier keys MUST be strictly absent.
        forbidden_expected_literals = (
            "dlrow olleh",
            "479001600",
            "832040",
            "1048576",
            "3628800",
            "92160",
            "[1, 2, 3, 4, 5, 6, 7, 8, 9]",
            "11111111",
            "HELLO WORLD",
        )
        with tarfile.open(env_tar, "r:gz") as tf:
            names = tf.getnames()
            assert "release.json" in names
            assert "world/world_config.json" in names
            release_manifest = json.loads(
                tf.extractfile("release.json").read().decode("utf-8")  # type: ignore[union-attr]
            )
            assert release_manifest["grader_mode"] == "normalized"
            assert release_manifest["max_turns"] == 10

            for member in tf.getmembers():
                if not member.isfile():
                    continue
                content = tf.extractfile(member).read().decode("utf-8")  # type: ignore[union-attr]
                assert "expected_output" not in content, f"leaked key in {member.name}"
                assert "expected_sha256" not in content, f"leaked hash in {member.name}"
                for secret_ans in forbidden_expected_literals:
                    assert secret_ans not in content, (
                        f"held-out expected answer {secret_ans!r} leaked into {member.name}"
                    )

        # Round-trip reload from sealed archives and solve task jupyter-039 with compact list format
        loaded = NotebookCellsRunner.from_sealed_release(
            env_tar,
            suite_archive=suite_tar,
            expected_env_digest=bundle["environment_release_digest"],
        )
        try:
            assert loaded.grader_mode == "normalized"
            assert loaded.max_turns == 10
            assert len(loaded.list_tasks(split=None)) == 46

            ep = loaded.open_episode("jupyter-039")
            res = ep.call_tool(
                "add_and_execute_code_cell",
                {"code": "nums = sorted([5, 3, 8, 1, 9, 2, 7, 4, 6])\nprint('[' + ','.join(map(str, nums)) + ']')"},
            )
            assert res.output == "[1,2,3,4,5,6,7,8,9]"
            ep.call_tool("final_answer", {"answer": res.output})
            verdict = ep.grade()
            ep.close()
            assert verdict["passed"] is True
            assert verdict["reward"] == 1.0
            assert verdict["world_state"]["episode"]["grader_mode"] == "normalized"
            assert verdict["world_state"]["raw_verifier"]["grader_mode"] == "normalized"
        finally:
            loaded.close()
    finally:
        runner.close()


# ---------------------------------------------------------------------------
# 6. INV-6 AST scan: e2b_code_interpreter is NEVER imported anywhere in src/
# ---------------------------------------------------------------------------


def test_inv6_no_e2b_code_interpreter_import_anywhere_in_src() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    src_dir = repo_root / "src"
    assert src_dir.is_dir()

    py_files = sorted(src_dir.rglob("*.py"))
    assert py_files, "expected python files under src/"

    offenders: list[str] = []
    for py_path in py_files:
        tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "e2b_code_interpreter" or alias.name.startswith(
                        "e2b_code_interpreter."
                    ):
                        offenders.append(f"{py_path}:{node.lineno}: import {alias.name}")
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                if mod == "e2b_code_interpreter" or mod.startswith(
                    "e2b_code_interpreter."
                ):
                    offenders.append(f"{py_path}:{node.lineno}: from {mod} import ...")

    assert offenders == [], f"INV-6 violation — nested e2b_code_interpreter imports found: {offenders}"


def test_max_turns_enforcement_and_reference_parity() -> None:
    runner = NotebookCellsRunner(
        benchmark_id="jupyter_agent",
        max_turns=3,
        answers_path=default_notebook_answers_path(),
    )
    try:
        ep = runner.open_episode("jupyter-037")
        r1 = ep.call_tool("add_and_execute_code_cell", {"code": "a = 1"})
        assert r1.finished is False
        r2 = ep.call_tool("add_and_execute_code_cell", {"code": "b = 2"})
        assert r2.finished is False
        r3 = ep.call_tool("add_and_execute_code_cell", {"code": "print(a + b)"})
        assert r3.finished is True
        assert ep.call_tool("get_notebook_state").error is True
        ep.close()

        parity = runner.run_reference_parity(sample_size=3)
        assert parity["total"] == 3
        assert parity["matched"] == 3
        assert parity["passed"] is True
        assert parity["is_matched"] is True
    finally:
        runner.close()


def test_ipykernel_session_error_message_and_timeout(tmp_path: Path) -> None:
    class _ErrorAndHangClient:
        def __init__(self) -> None:
            self._seq = 0
            self._iopub: list[dict[str, Any]] = []

        def start_channels(self) -> None:
            return None

        def wait_for_ready(self, timeout: float = 10.0) -> None:
            _ = timeout

        def execute(self, code: str, *, store_history: bool = True) -> str:
            _ = store_history
            self._seq += 1
            msg_id = f"m-{self._seq}"
            if self._seq == 1:
                self._iopub.append(
                    {
                        "parent_header": {"msg_id": msg_id},
                        "msg_type": "status",
                        "content": {"execution_state": "idle"},
                    }
                )
            elif "1/0" in code:
                self._iopub.extend(
                    [
                        {
                            "parent_header": {"msg_id": msg_id},
                            "msg_type": "error",
                            "content": {
                                "ename": "ZeroDivisionError",
                                "evalue": "division by zero",
                                "traceback": ["ZeroDivisionError: division by zero"],
                            },
                        },
                        {
                            "parent_header": {"msg_id": msg_id},
                            "msg_type": "status",
                            "content": {"execution_state": "idle"},
                        },
                    ]
                )
            return msg_id

        def get_iopub_msg(self, timeout: float = 0.25) -> dict[str, Any]:
            if self._iopub:
                return self._iopub.pop(0)
            import time

            time.sleep(min(timeout, 0.05))
            raise queue.Empty()

        def get_shell_msg(self, timeout: float = 1.0) -> dict[str, Any]:
            _ = timeout
            raise queue.Empty()

        def stop_channels(self) -> None:
            return None

    class _FakeKM:
        def __init__(self, kernel_name: str = "python3") -> None:
            self.kernel_name = kernel_name
            self.kernel = None
            self.alive = True
            self.shutdown_called = False
            self._client = _ErrorAndHangClient()

        def start_kernel(self, **kwargs: Any) -> None:
            _ = kwargs

        def client(self) -> _ErrorAndHangClient:
            return self._client

        def is_alive(self) -> bool:
            return self.alive

        def shutdown_kernel(self, now: bool = True) -> None:
            _ = now
            self.alive = False
            self.shutdown_called = True

    ws = tmp_path / "ws_err"
    ws.mkdir()
    session = IpykernelSession(
        ws, cell_timeout_seconds=0.2, _kernel_manager_factory=_FakeKM
    )
    try:
        err_res = session.execute("1/0")
        assert err_res.success is False
        assert err_res.error_name == "ZeroDivisionError"
        assert "division by zero" in (err_res.error or "")

        to_res = session.execute("while True: pass", timeout_seconds=0.15)
        assert to_res.success is False
        assert to_res.error_name == "TimeoutError"
        assert session.is_alive is False
    finally:
        session.shutdown()


# ---------------------------------------------------------------------------
# 7. Gate G1 remediation regressions (P1-1, P1-2, P2-B, P2-D, P2-H)
# ---------------------------------------------------------------------------


def test_p1_1_ipykernel_connection_file_in_runtime_dir_and_chowned_to_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1-1 / C13: connection_file lives inside runtime_dir, mode 0o600, chowned before start_kernel."""
    agent_uid = os.getuid() + 210
    agent_gid = os.getgid() + 210
    monkeypatch.setattr(
        nb_kernel_mod,
        "_resolve_user_uid_gid",
        lambda u: (agent_uid, agent_gid) if u == "svc-agent-0" else (_ for _ in ()).throw(KeyError(u)),
    )

    events: list[tuple[str, Any]] = []

    def _spy_chown(root: Path, uid: int, gid: int) -> None:
        events.append(("chown", Path(root), uid, gid))

    monkeypatch.setattr(nb_kernel_mod, "_chown_tree", _spy_chown)

    class _NoOpClient:
        def start_channels(self) -> None:
            return None

        def wait_for_ready(self, timeout: float = 10.0) -> None:
            _ = timeout

        def execute(self, code: str, *, store_history: bool = True) -> str:
            _ = code, store_history
            return "m-1"

        def get_iopub_msg(self, timeout: float = 0.25) -> dict[str, Any]:
            _ = timeout
            return {
                "parent_header": {"msg_id": "m-1"},
                "msg_type": "status",
                "content": {"execution_state": "idle"},
            }

        def get_shell_msg(self, timeout: float = 1.0) -> dict[str, Any]:
            _ = timeout
            raise queue.Empty()

        def stop_channels(self) -> None:
            return None

    class _RecordingKM:
        def __init__(self, kernel_name: str = "python3") -> None:
            self.kernel_name = kernel_name
            self.cache_ports: bool = True  # matches jupyter_client 8.9.1 default
            self.connection_file: str = ""
            self.kernel = None
            self.alive = True
            self._client = _NoOpClient()
            self._written_inode: int | None = None

        def write_connection_file(self) -> None:
            assert self.connection_file, "connection_file must be set before write_connection_file()"
            p = Path(self.connection_file)
            p.write_text('{"ip": "127.0.0.1"}\n', encoding="utf-8")
            os.chmod(p, 0o644)
            self._written_inode = p.stat().st_ino
            events.append(("write_connection_file", p))

        def start_kernel(self, **kwargs: Any) -> None:
            p = Path(self.connection_file)
            # Model jupyter_client 8.9.1 LocalProvisioner._reconcile_connection_info:
            # when cache_ports is left True, port reassignment unlinks the chowned file
            # and recreates a control-owned 0o600 inode unreadable by svc-agent-0.
            if self.cache_ports:
                p.unlink()
                p.write_text('{"ip": "127.0.0.1", "reassigned": true}\n', encoding="utf-8")
                os.chmod(p, 0o600)
                raise PermissionError(
                    f"reconcile overwrote agent-owned {p} because cache_ports=True"
                )
            assert p.stat().st_ino == self._written_inode
            mode = stat.S_IMODE(p.stat().st_mode)
            events.append(("start_kernel", p, mode, kwargs.get("user"), kwargs.get("group")))

        def client(self) -> _NoOpClient:
            return self._client

        def is_alive(self) -> bool:
            return self.alive

        def shutdown_kernel(self, now: bool = True) -> None:
            _ = now
            self.alive = False

    ws = tmp_path / "ws_uid"
    ws.mkdir()
    session = IpykernelSession(
        ws,
        run_as_user="svc-agent-0",
        _kernel_manager_factory=_RecordingKM,
    )
    try:
        cf = session.connection_file
        assert cf is not None
        assert session._runtime_dir is not None
        assert cf.parent == session._runtime_dir
        assert cf.name == "kernel.json"

        # Ordering: write_connection_file -> chown(kernel.json, agent_uid, agent_gid) -> start_kernel
        write_idx = next(i for i, e in enumerate(events) if e[0] == "write_connection_file")
        chown_cf_idx = next(
            i for i, e in enumerate(events) if e[0] == "chown" and e[1] == cf
        )
        start_idx = next(i for i, e in enumerate(events) if e[0] == "start_kernel")
        assert write_idx < chown_cf_idx < start_idx
        assert events[chown_cf_idx] == ("chown", cf, agent_uid, agent_gid)
        # Mode 0o600 and distinct UID/GID passed to start_kernel
        assert events[start_idx] == ("start_kernel", cf, 0o600, agent_uid, agent_gid)
    finally:
        session.shutdown()

    # Linux-root live distinct-UID verification (matches test_distinct_uid_shell.py pattern)
    if sys.platform.startswith("linux") and os.geteuid() == 0:
        import pwd

        try:
            pw = pwd.getpwnam("svc-agent-0")
        except KeyError:
            pw = None
        if pw is not None and nb_kernel_mod.is_ipykernel_available():
            live_ws = tmp_path / "ws_live_uid"
            live_ws.mkdir()
            nb_kernel_mod._chown_tree(live_ws, pw.pw_uid, pw.pw_gid)
            live_sess = IpykernelSession(live_ws, run_as_user="svc-agent-0")
            try:
                assert live_sess.connection_file is not None
                st = live_sess.connection_file.stat()
                assert st.st_uid == pw.pw_uid
                assert st.st_gid == pw.pw_gid
                assert stat.S_IMODE(st.st_mode) == 0o600
                res = live_sess.execute("import os; print(os.getuid())")
                assert res.success is True
                assert res.stdout.strip() == str(pw.pw_uid)
            finally:
                live_sess.shutdown()


def test_p1_2_no_expected_outputs_in_notebook_source_and_seal_requires_answers(
    tmp_path: Path,
) -> None:
    """P1-2 / INV-2: zero expected_output values live inside src/fi/alk/bench/runners/_notebook/."""
    answers_path = default_notebook_answers_path()
    assert answers_path.is_file()
    answers = load_notebook_task_answers(answers_path)
    assert len(answers) == 46
    answer_values = set(answers.values())

    # 1. Bundled JUPYTER_TASKS carry NO expected_output at all
    assert all(t.expected_output is None for t in JUPYTER_TASKS)
    default_runner = NotebookCellsRunner(benchmark_id="jupyter_agent")
    try:
        assert default_runner._verifier_tasks == {}
        # Sealing without an available answers file MUST fail closed with notebook_answers_missing
        with pytest.raises(BenchError, match="notebook_answers_missing"):
            default_runner.seal_release_bundle(
                tmp_path / "missing_answers_seal",
                answers_path=tmp_path / "does_not_exist.json",
            )
    finally:
        default_runner.close()

    # 2. AST & source scan over src/fi/alk/bench/runners/_notebook/
    nb_dir = Path(__file__).resolve().parents[2] / "src" / "fi" / "alk" / "bench" / "runners" / "_notebook"
    py_files = sorted(nb_dir.rglob("*.py"))
    assert py_files

    non_prompt_unique_answers = (
        "dlrow olleh",
        "479001600",
        "832040",
        "1048576",
        "3628800",
        "92160",
        "[1, 2, 3, 4, 5, 6, 7, 8, 9]",
        "11111111",
        "HELLO WORLD",
        "224.6",
        "3025",
        "53.0",
        "0.965",
        "5050",
        "6765",
        "89.3",
        "1540",
    )
    for py_path in py_files:
        src = py_path.read_text(encoding="utf-8")
        for secret in non_prompt_unique_answers:
            assert secret not in src, f"P1-2 leak: answer {secret!r} found in {py_path}"
        tree = ast.parse(src, filename=str(py_path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                assert node.value not in answer_values, (
                    f"P1-2 leak: literal string {node.value!r} in {py_path}:{node.lineno} "
                    "matches a held-out notebook answer"
                )


def test_p2_b_cell_output_image_and_error_size_caps(tmp_path: Path) -> None:
    """P2-B: cap images (max 8, max 2 MiB each), text (64 KiB), and error (16 KiB) with markers."""
    oversized_img = "A" * (MAX_IMAGE_BASE64_BYTES + 1024)
    small_img = "iVBORw0KGgo="
    big_stdout = "s" * (MAX_CELL_TEXT_BYTES + 5000)
    big_error = "e" * (MAX_CELL_ERROR_BYTES + 5000)

    # Direct bound_cell_result check
    raw = CellResult(
        stdout=big_stdout,
        stderr=big_stdout,
        error=big_error,
        error_name="ValueError",
        text_results=["t" * (MAX_CELL_TEXT_BYTES + 2000)],
        images=[oversized_img] + [small_img] * (MAX_CELL_IMAGES + 4),
        execution_count=1,
        success=False,
    )
    bounded = bound_cell_result(raw)
    assert len(bounded.images) == MAX_CELL_IMAGES
    assert all(img == small_img for img in bounded.images)
    assert "[truncated stdout" in bounded.stdout
    assert "[truncated stderr" in bounded.stderr
    assert "[truncated error" in (bounded.error or "")
    assert len((bounded.error or "").encode("utf-8")) < MAX_CELL_ERROR_BYTES + 128
    assert len(bounded.stdout.encode("utf-8")) < MAX_CELL_TEXT_BYTES + 128
    assert any("[truncated images:" in t for t in bounded.text_results)

    # IpykernelSession streaming enforcement check (200 images -> only 8 kept in memory)
    class _SpamClient:
        def __init__(self) -> None:
            self._seq = 0
            self._iopub: list[dict[str, Any]] = []

        def start_channels(self) -> None:
            return None

        def wait_for_ready(self, timeout: float = 10.0) -> None:
            _ = timeout

        def execute(self, code: str, *, store_history: bool = True) -> str:
            _ = code, store_history
            self._seq += 1
            mid = f"spam-{self._seq}"
            if self._seq == 1:
                self._iopub.append(
                    {"parent_header": {"msg_id": mid}, "msg_type": "status", "content": {"execution_state": "idle"}}
                )
            else:
                # 1 oversized image + 20 normal images + huge stdout + huge error
                self._iopub.append(
                    {"parent_header": {"msg_id": mid}, "msg_type": "display_data", "content": {"data": {"image/png": oversized_img}}}
                )
                for _ in range(20):
                    self._iopub.append(
                        {"parent_header": {"msg_id": mid}, "msg_type": "display_data", "content": {"data": {"image/png": small_img}}}
                    )
                self._iopub.append(
                    {"parent_header": {"msg_id": mid}, "msg_type": "stream", "content": {"name": "stdout", "text": big_stdout}}
                )
                self._iopub.append(
                    {"parent_header": {"msg_id": mid}, "msg_type": "error", "content": {"ename": "RuntimeError", "evalue": big_error, "traceback": []}}
                )
                self._iopub.append(
                    {"parent_header": {"msg_id": mid}, "msg_type": "status", "content": {"execution_state": "idle"}}
                )
            return mid

        def get_iopub_msg(self, timeout: float = 0.25) -> dict[str, Any]:
            _ = timeout
            if not self._iopub:
                raise queue.Empty()
            return self._iopub.pop(0)

        def get_shell_msg(self, timeout: float = 1.0) -> dict[str, Any]:
            _ = timeout
            raise queue.Empty()

        def stop_channels(self) -> None:
            return None

    class _SpamKM:
        def __init__(self, kernel_name: str = "python3") -> None:
            self.kernel_name = kernel_name
            self.connection_file = ""
            self.kernel = None
            self.alive = True
            self._client = _SpamClient()

        def start_kernel(self, **kwargs: Any) -> None:
            _ = kwargs

        def client(self) -> _SpamClient:
            return self._client

        def is_alive(self) -> bool:
            return self.alive

        def shutdown_kernel(self, now: bool = True) -> None:
            _ = now
            self.alive = False

    ws = tmp_path / "ws_caps"
    ws.mkdir()
    sess = IpykernelSession(ws, _kernel_manager_factory=_SpamKM)
    try:
        res = sess.execute("spam()")
        assert len(res.images) == MAX_CELL_IMAGES
        assert "[truncated stdout" in res.stdout
        assert "[truncated error" in (res.error or "")
        assert any("[truncated images:" in t for t in res.text_results)
    finally:
        sess.shutdown()


def test_p2_d_missing_expected_output_returns_errored_ungraded_never_zero() -> None:
    """P2-D / INV-1: missing or empty expected_output returns ungraded / Status.ERRORED, reward=None."""
    runner = NotebookCellsRunner(benchmark_id="jupyter_agent", prefer_ipykernel=False)
    try:
        for bad_vf in ({"task_id": "jupyter-037"}, {"task_id": "jupyter-037", "expected_output": "   "}):
            verdict = runner.grade_trial(
                {"task_id": "jupyter-037", "submitted_answer": "110", "last_output": "110"},
                verifier_spec=bad_vf,
                task_id="jupyter-037",
            )
            assert verdict["reward"] is None
            assert verdict["errored"] is True
            assert verdict["grading_status"] == "ungraded"
            assert verdict["status"] == "errored"
            assert verdict["failure_code"] == "missing_expected_output"
            assert verdict["details"]["failure_code"] == "missing_expected_output"
    finally:
        runner.close()


def test_p2_h_normalized_grader_rejects_answer_spraying() -> None:
    """P2-H: a 254-char answer spray holding all 46 answers MUST fail normalized mode on every task."""
    answers = load_notebook_task_answers(default_notebook_answers_path())
    unique_answers = list(dict.fromkeys(answers.values()))
    spray = " ".join(unique_answers)
    assert len(spray) >= 200, f"expected >=200 char spray, got {len(spray)}"

    for tid, expected in answers.items():
        ok, _ = grade_notebook_output(expected, spray, mode="normalized")
        assert ok is False, f"normalized mode accepted answer spray for {tid} ({expected!r})"

    # Short numeric spray under 128 chars must also be rejected
    short_num_spray = "3 4 6 7 8 9 12 14 25 27 32 45 47 110 150"
    ok_num, _ = grade_notebook_output("14", short_num_spray, mode="normalized")
    assert ok_num is False

    # Short text substring spray must also be rejected
    ok_y, _ = grade_notebook_output("y", "hello from jupyter", mode="normalized")
    assert ok_y is False
    ok_true, _ = grade_notebook_output("True", "NotTrue", mode="normalized")
    assert ok_true is False


