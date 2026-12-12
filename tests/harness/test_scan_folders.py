from __future__ import annotations

import multiprocessing.process
import os
import signal
import time
from pathlib import Path
from typing import Any

import pytest

from fi.alk.harness import scan_folders
from fi.alk.harness.framework_detection import detect_framework
from fi.alk.harness.scan_folders import (
    ClockRanOut,
    FolderChecker,
    FolderCheckerBroken,
    FolderWord,
)
from fi.alk.harness.source_folder import agent_folder

CREW = "from crewai import Crew\nCrew()\n"
AUTOGEN = "from autogen_agentchat.agents import AssistantAgent\nAssistantAgent()\n"
OPENAI_AGENT = "from agents import Agent\nAgent()\n"
PLAIN = "print('hello')\n"
SITE = ".venv/lib/python3.12/site-packages"
# The first check in a session also starts the fork server, which imports the kit.
FIRST_CHECK_SECONDS = 120.0
# Killing and reaping a stopped child, on a loaded machine.
KILL_MARGIN_SECONDS = 4.0
UNKNOWN = {"name": "unknown", "version": None, "label": None}
FOLDERS = {
    "": None,
    "crew": {"name": "crewai", "version": None, "label": None},
    "autogen": {"name": "other", "version": None, "label": "autogen"},
    "oa": {"name": "openai_agents", "version": None, "label": None},
    "plain": {"name": "none", "version": None, "label": None},
}


def _write(folder: Path, files: dict[str, str]) -> None:
    for relative, content in files.items():
        path = folder / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


def _repo(tmp_path: Path) -> Path:
    source = tmp_path / "repo"
    _write(
        source,
        {
            "crew/main.py": CREW,
            "autogen/main.py": AUTOGEN,
            "oa/main.py": OPENAI_AGENT,
            "plain/main.py": PLAIN,
            # Installed packages without openai-agents: a check that read them would drop
            # the `agents` import, so the word shows which package folder the child used.
            f"{SITE}/requests-2.0.dist-info/METADATA": "Version: 2.0\n",
            f"oa/{SITE}/requests-2.0.dist-info/METADATA": "Version: 2.0\n",
        },
    )
    return source


def _later(seconds: float) -> float:
    return time.monotonic() + seconds


def _gone(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


def _kill_if_alive(pid: int | None) -> None:
    if pid is not None and not _gone(pid):
        os.kill(pid, signal.SIGKILL)


def _exits_three(conn: Any) -> None:
    os._exit(3)


def _refuses_to_start(self: Any) -> None:
    raise OSError("no processes left")


def test_each_folder_gets_the_builds_framework_word(tmp_path: Path) -> None:
    source = _repo(tmp_path)
    words: dict[str, FolderWord] = {}
    pids = set()
    with FolderChecker() as checker:
        for subfolder in FOLDERS:
            words[subfolder] = checker.check(
                source, subfolder, deadline=_later(FIRST_CHECK_SECONDS)
            )
            pids.add(checker.pid)

    for subfolder, expected in FOLDERS.items():
        answer = detect_framework(
            agent_folder(source, subfolder) if subfolder else source,
            repo_root=source,
            package_dir=None,
        )
        assert words[subfolder] == FolderWord(
            {"name": answer["name"], "version": None, "label": answer.get("label")},
            finished=True,
        )
        assert set(words[subfolder].framework) == {"name", "version", "label"}
        if expected is not None:
            assert words[subfolder].framework == expected
    assert len(pids) == 1
    assert None not in pids and os.getpid() not in pids


def test_the_clock_ends_a_stopped_child(tmp_path: Path) -> None:
    source = _repo(tmp_path)
    stopped: int | None = None
    try:
        with FolderChecker() as checker:
            checker.check(source, "crew", deadline=_later(FIRST_CHECK_SECONDS))
            stopped = checker.pid
            assert stopped is not None
            os.kill(stopped, signal.SIGSTOP)

            started = time.monotonic()
            with pytest.raises(ClockRanOut):
                checker.check(source, "plain", deadline=started + 1.0)

            assert time.monotonic() - started < 1.0 + KILL_MARGIN_SECONDS
            assert checker.pid is None
            assert _gone(stopped)

            with pytest.raises(ClockRanOut):
                checker.check(source, "autogen", deadline=time.monotonic() - 1.0)
            assert checker.pid is None

            word = checker.check(source, "plain", deadline=_later(FIRST_CHECK_SECONDS))
            assert word == FolderWord(FOLDERS["plain"], finished=True)
            assert checker.pid not in (None, stopped)
    finally:
        _kill_if_alive(stopped)


def test_the_child_is_restarted_after_a_kill(tmp_path: Path) -> None:
    source = _repo(tmp_path)
    killed: int | None = None
    try:
        with FolderChecker() as checker:
            first = checker.check(source, "crew", deadline=_later(FIRST_CHECK_SECONDS))
            assert first == FolderWord(FOLDERS["crew"], finished=True)
            killed = checker.pid
            assert killed is not None
            os.kill(killed, signal.SIGKILL)

            word = checker.check(source, "autogen", deadline=_later(FIRST_CHECK_SECONDS))

            assert word == FolderWord(UNKNOWN, finished=False)
            assert _gone(killed)

            again = checker.check(source, "plain", deadline=_later(FIRST_CHECK_SECONDS))
            assert again == FolderWord(FOLDERS["plain"], finished=True)
            assert checker.pid not in (None, killed)
    finally:
        _kill_if_alive(killed)


def test_a_child_that_cannot_start_is_broken(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _repo(tmp_path)

    # The target is looked up when the child starts, so the child runs this one and exits 3.
    monkeypatch.setattr(scan_folders, "_serve", _exits_three)
    with FolderChecker() as checker:
        with pytest.raises(FolderCheckerBroken, match="exit code 3"):
            checker.check(source, "crew", deadline=_later(FIRST_CHECK_SECONDS))
        assert checker.pid is None
    monkeypatch.undo()

    monkeypatch.setattr(multiprocessing.process.BaseProcess, "start", _refuses_to_start)
    with FolderChecker() as checker:
        with pytest.raises(FolderCheckerBroken, match="could not start"):
            checker.check(source, "crew", deadline=_later(FIRST_CHECK_SECONDS))
        assert checker.pid is None


def test_exit_never_raises(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = _repo(tmp_path)

    assert FolderChecker().__exit__(None, None, None) is None

    with FolderChecker() as checker:
        checker.check(source, "crew", deadline=_later(FIRST_CHECK_SECONDS))
        ended = checker.pid
        assert ended is not None
    assert checker.pid is None
    assert _gone(ended)
    assert checker.__exit__(None, None, None) is None

    stuck = FolderChecker()
    stuck.check(source, "crew", deadline=_later(FIRST_CHECK_SECONDS))
    alive = stuck.pid
    assert alive is not None
    real_kill = os.kill

    def refuse(pid: int, sig: int) -> None:
        raise PermissionError("not allowed")

    monkeypatch.setattr(os, "kill", refuse)
    try:
        assert stuck.__exit__(None, None, None) is None
        assert stuck.pid is None
    finally:
        monkeypatch.undo()
        try:
            real_kill(alive, signal.SIGKILL)
        except ProcessLookupError:
            pass


def test_a_fault_in_the_check_comes_back_as_a_trace(tmp_path, monkeypatch) -> None:
    """Only a folder the build refuses is a plain ``unknown``; a fault inside the framework
    check itself (here in ``folder_findings``, below detect_framework's own catch) is sent
    back with its trace, so the parent logs it and marks the row unfinished."""
    import fi.alk.harness.framework_detection as fd

    def broken(*args, **kwargs):
        raise KeyError("a fault in the check")

    monkeypatch.setattr(fd, "folder_findings", broken)
    (tmp_path / "agent.py").write_text(CREW, encoding="utf-8")
    assert fd.detect_framework(tmp_path) == {"name": "unknown", "version": None}
    answer = scan_folders._answer(tmp_path, "")
    assert set(answer) == {scan_folders._FAILED}
    assert "KeyError" in answer[scan_folders._FAILED]

    assert scan_folders._answer(tmp_path, "no/such/folder") == {"name": "unknown", "version": None}


def test_running_out_of_memory_in_the_check_comes_back_as_a_trace(tmp_path, monkeypatch) -> None:
    """A MemoryError inside one folder's check is that folder's problem: it comes back with its
    trace, as any other fault does, and the child's loop goes on to the next folder. This
    differs on purpose from the walk, which re-raises a MemoryError: the walk runs in the scan's
    own process, while this runs in the child, where ending it would only lose every later
    folder's word. `_serve` leaves its loop only on EOFError or OSError, so an answer here is
    the loop going on."""
    import fi.alk.harness.framework_detection as fd

    def out_of_memory(*args, **kwargs):
        raise MemoryError()

    monkeypatch.setattr(fd, "folder_findings", out_of_memory)
    (tmp_path / "agent.py").write_text(CREW, encoding="utf-8")

    answer = scan_folders._answer(tmp_path, "")

    assert set(answer) == {scan_folders._FAILED}
    assert "MemoryError" in answer[scan_folders._FAILED]


def test_a_failed_answer_marks_the_row_unfinished_and_logs_the_trace(tmp_path, caplog) -> None:
    """The parent's half: a child answer carrying a trace becomes an unfinished ``unknown``,
    kept for the folder, with the trace in the log."""

    class _Conn:
        def send(self, message: object) -> None:
            pass

        def poll(self, timeout: float) -> bool:
            return True

        def recv(self) -> object:
            return {scan_folders._FAILED: "Traceback (most recent call last):\nKeyError: 'x'"}

    checker = FolderChecker()
    checker._process = object()  # a started child, as far as check() can tell
    checker._conn = _Conn()
    try:
        with caplog.at_level("WARNING", logger=scan_folders.logger.name):
            word = checker.check(tmp_path, "", deadline=time.monotonic() + 30)
    finally:
        checker._process = None
        checker._conn = None

    assert word.finished is False
    assert word.framework["name"] == "unknown"
    assert "the check failed in the child" in caplog.text and "KeyError" in caplog.text
    assert checker.check(tmp_path, "", deadline=time.monotonic() + 30).finished is False


def test_folder_checker_carries_and_caches_instrumentation_fields(tmp_path: Path) -> None:
    source = tmp_path / "repo"
    _write(
        source,
        {
            "py_agent/main.py": "from langgraph.graph import StateGraph\nfrom fi_instrumentation import register\nStateGraph(dict)\n",
            "ts_agent/package.json": '{"dependencies":{"@langchain/langgraph":"^1.0.0","@traceai/langchain":"^1.0.0"}}\n',
            "ts_agent/src/graph.ts": (
                "import { StateGraph } from '@langchain/langgraph';\n"
                "export const g = new StateGraph<any>(s);\n"
            ),
            "ts_agent/scripts/helper.py": "import json\n",
        },
    )

    with FolderChecker() as checker:
        py_first = checker.check(source, "py_agent", deadline=_later(FIRST_CHECK_SECONDS))
        py_cached = checker.check(source, "py_agent", deadline=_later(FIRST_CHECK_SECONDS))
        ts_first = checker.check(source, "ts_agent", deadline=_later(FIRST_CHECK_SECONDS))
        ts_cached = checker.check(source, "ts_agent", deadline=_later(FIRST_CHECK_SECONDS))

    assert py_first == py_cached
    assert py_first.framework == {"name": "langgraph", "version": None, "label": None}
    assert py_first.js_framework is None
    assert py_first.instrumentation == "traceai"
    assert py_first.node_instrumentation == "none"

    assert ts_first == ts_cached
    assert ts_first.framework == {"name": "unknown", "version": None, "label": None}
    assert ts_first.js_framework == {"name": "langgraph", "version": None, "label": None}
    assert ts_first.instrumentation == "none"
    assert ts_first.node_instrumentation == "traceai"


def test_folder_checker_separates_python_and_js_frameworks_in_mixed_folder(
    tmp_path: Path,
) -> None:
    source = tmp_path / "repo"
    _write(
        source,
        {
            "mixed/crew.py": "from crewai import Crew\nCrew()\n",
            "mixed/src/graph.ts": (
                "import { StateGraph } from '@langchain/langgraph';\n"
                "export const g = new StateGraph<any>(s);\n"
            ),
            "plain_js/crew.py": "from crewai import Crew\nCrew()\n",
            "plain_js/web/ui.ts": "export const answer = 42;\n",
        },
    )

    with FolderChecker() as checker:
        mixed_first = checker.check(source, "mixed", deadline=_later(FIRST_CHECK_SECONDS))
        mixed_cached = checker.check(source, "mixed", deadline=_later(FIRST_CHECK_SECONDS))
        plain_word = checker.check(source, "plain_js", deadline=_later(FIRST_CHECK_SECONDS))

    assert mixed_first == mixed_cached
    assert mixed_first.framework == {"name": "crewai", "version": None, "label": None}
    assert mixed_first.js_framework == {"name": "langgraph", "version": None, "label": None}
    assert set(mixed_first.js_framework) == {"name", "version", "label"}

    assert plain_word.framework == {"name": "crewai", "version": None, "label": None}
    assert plain_word.js_framework == {"name": "unknown", "version": None, "label": None}
    assert set(plain_word.js_framework) == {"name", "version", "label"}
