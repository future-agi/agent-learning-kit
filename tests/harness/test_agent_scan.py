"""The find-agents mode: what it refuses, the file it leaves on every path, and the cost it leaves."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import math
import os
import shutil
import stat
import sys
import time
from pathlib import Path

import pytest
from fi.alk.harness import agent_scan, reading_entry, scan_folders, scan_walk, spend
from fi.alk.harness.agent_scan import FIND_AGENTS, _check_job, _hints, _work
from fi.alk.harness.job import (
    FailureDomain,
    HarnessJob,
    HarnessStage,
    RepositorySource,
    SourceKind,
)
from fi.alk.harness.scan_ai import AiOutcome
from fi.alk.harness.scan_document import (
    MAX_AGENTS,
    Row,
    ScanResultInvalid,
    wire_problems,
)
from fi.alk.harness.scan_env_ai import EnvAiOutcome
from fi.alk.harness.scan_folders import ClockRanOut, FolderCheckerBroken, FolderWord
from fi.alk.harness.scan_walk import Candidate, WalkResult

GRAPH = "from langgraph.graph import StateGraph\nStateGraph(dict)\n"
SCRIPT_AGENT = (
    "import { runAgentLoop } from './loop';\n"
    "export const agent = runAgentLoop({ llm, tools: [] });\n"
)
LISTED_SCRIPT_AGENT = (
    "import { createReactAgent } from '@langchain/langgraph/prebuilt';\n"
    "export const agent = createReactAgent({ llm, tools: [] });\n"
)
MODEL_HELPER = (
    "from langchain_openai import ChatOpenAI\n"
    "def judge(x):\n"
    "    return ChatOpenAI().invoke(x)\n"
)
# A TypeScript agent the walk can't list, beside a Python file that only calls a model.
SCRIPT_BESIDE_A_HELPER = {
    "web/src/agent.ts": SCRIPT_AGENT,
    "backend/judge.py": MODEL_HELPER,
}
CLIENT = "from openai import OpenAI\nOpenAI()\n"
# Both kinds of file that only call a model: a chat model, and a provider's own client.
HELPERS = {"chat_model": MODEL_HELPER, "client": CLIENT}
PLAIN = "def main():\n    return 1\n"
COMMIT = "AB" * 20
# Plain code outside the side folders and one client inside them: the walk lists only a side
# agent, so the model is asked. A test file is never an agent, so the client is an example.
SIDE_ONLY = {"app/main.py": PLAIN, "examples/bot.py": CLIENT}
AI_SENTENCE = "Found by the AI step, not by the code check."


class FakeChecker:
    """Answers every folder at once. From call ``fail_at`` on (counted from 1) it raises ``error``."""

    def __init__(self) -> None:
        self.name = "langgraph"
        self.instrumentation = "none"
        self.node_instrumentation = "none"
        self.fail_at: int | None = None
        self.error: Exception = ClockRanOut("the clock ran out")
        self.calls: list[str] = []

    def __enter__(self) -> FakeChecker:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def check(self, source, subfolder, *, deadline, clock=None) -> FolderWord:
        self.calls.append(subfolder)
        if self.fail_at is not None and len(self.calls) >= self.fail_at:
            raise self.error
        return FolderWord(
            {"name": self.name, "version": None, "label": None},
            finished=True,
            instrumentation=self.instrumentation,
            node_instrumentation=self.node_instrumentation,
        )


class FakeAi:
    """The model step: one turn ends, then ``during`` runs, then ``outcome`` comes back."""

    def __init__(self) -> None:
        self.outcome = _outcome("empty")
        self.during = None
        self.calls: list[dict] = []

    async def __call__(self, source, *, hints, seconds, on_turn_end) -> AiOutcome:
        self.calls.append({"source": source, "hints": hints, "seconds": seconds})
        on_turn_end()
        if self.during is not None:
            self.during()
        return self.outcome


def _outcome(
    kind, pairs=(), *, refused=0, complete=True, retryable=False, uncarried=0
) -> AiOutcome:
    return AiOutcome(
        kind, tuple(pairs), refused, complete, retryable, "fixed words", uncarried
    )


@pytest.fixture(autouse=True)
def _fresh_state(monkeypatch, tmp_path):
    monkeypatch.delenv(spend.JOURNAL_ALIAS, raising=False)
    monkeypatch.setattr(spend, "_path", None)
    # The machine's own secrets files must not decide what a test sees masked.
    monkeypatch.setattr(reading_entry, "_SECRET_FILES", (tmp_path / "no-secrets.json",))
    monkeypatch.setattr(agent_scan, "CLOCK", 1200.0)
    monkeypatch.setattr(agent_scan, "AI_SECONDS", 600.0)
    # The scan reads these when it starts, so the machine's own settings mustn't decide a test.
    monkeypatch.delenv(agent_scan.CLOCK_ENV, raising=False)
    monkeypatch.delenv(agent_scan.AI_ENV, raising=False)
    spend._stages.clear()
    yield
    spend._stages.clear()


@pytest.fixture(autouse=True)
def checker(monkeypatch) -> FakeChecker:
    fake = FakeChecker()
    monkeypatch.setattr(agent_scan, "FolderChecker", lambda: fake)
    return fake


class FakeEnvAi:
    def __init__(self) -> None:
        self.outcome = EnvAiOutcome({}, complete=True)
        self.calls: list[dict] = []

    async def __call__(self, source, rows, *, seconds, on_turn_end) -> EnvAiOutcome:
        self.calls.append(
            {
                "source": source,
                "entries": [r.candidate.entry for r in rows],
                "seconds": seconds,
            }
        )
        return self.outcome


@pytest.fixture(autouse=True)
def ai(monkeypatch) -> FakeAi:
    fake = FakeAi()
    monkeypatch.setattr(agent_scan, "run_ai_step", fake)
    return fake


@pytest.fixture(autouse=True)
def env_ai(monkeypatch) -> FakeEnvAi:
    fake = FakeEnvAi()
    monkeypatch.setattr(agent_scan, "classify_required_envs", fake)
    return fake


def _write(folder: Path, files: dict[str, str]) -> Path:
    for relative, content in files.items():
        path = folder / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return folder


def _job(kind: str = "github", **source: object) -> HarnessJob:
    return HarnessJob.model_validate(_job_data(kind, **source))


def _job_data(kind: str = "github", **source: object) -> dict:
    sources = {
        "github": {
            "kind": "github",
            "visibility": "public",
            "repository": "acme/support-bot",
            "commit_sha": COMMIT,
        },
        "archive": {"kind": "archive", "archive_artifact_id": "upload-1"},
    }
    return {
        "job_id": "job",
        "run_id": "run",
        "execution": "hosted",
        "source": {**sources[kind], **source},
        "runtime": {"isolation": "dedicated_vm"},
        "agent": {"connector": "auto"},
    }


def _scan(job: HarnessJob, source: Path, output: Path) -> int:
    return asyncio.run(_work(job, source, output))


def _read_mode(kind: str, source: Path, output: Path) -> int:
    """The whole mode, through the helper that runs every reading, from a job file."""
    job_path = output.parent / f"job-{output.name}.json"
    job_path.write_text(json.dumps(_job_data(kind)), encoding="utf-8")
    return reading_entry.run_reading_mode(
        FIND_AGENTS, job_path=job_path, source=source, output=output
    )


def _read(output: Path, name: str) -> dict:
    return json.loads((output / name).read_text(encoding="utf-8"))


def _agents(output: Path) -> dict:
    document = _read(output, "agents.json")
    assert wire_problems(document) == []
    if document["error"] is not None:
        assert document["error"]["message"].strip()
    return document


def _entries(document: dict) -> list[str]:
    return [agent["entry"] for agent in document["agents"]]


def _candidate(entry: str, subfolder: str, *, side: bool = True) -> Candidate:
    return Candidate(
        entry=entry,
        subfolder=subfolder,
        sign="client",
        side=side,
        builds=(),
        build_may_stop="",
        partial=False,
        env_names=(),
        tools=0,
        prompt_files=0,
        evidence=(),
    )


def _walk(**changes: object) -> WalkResult:
    values: dict = {
        "agents": (),
        "more_than_fifty": False,
        "stopped": "",
        "unread_files": 0,
        "source_outside_side": True,
        "candidate_outside_side": False,
        "script_outside_side": False,
        "only_weak_outside_side": False,
        "paths_left_out": 0,
        "upload_others": 0,
        "upload_others_side": 0,
    }
    values.update(changes)
    return WalkResult(**values)


def _tree(folder: Path, leave_out: Path) -> dict[str, tuple[int, int]]:
    seen = {}
    for directory, directories, files in os.walk(folder, followlinks=False):
        for name in directories + files:
            path = Path(directory, name)
            if path == leave_out or leave_out in path.parents:
                continue
            status = os.lstat(path)
            seen[str(path)] = (status.st_size, status.st_mtime_ns)
    return seen


def test_a_remote_source_or_a_subfolder_is_refused() -> None:
    github = _job()
    jobs = [
        github.model_copy(
            update={
                "source": RepositorySource.model_construct(
                    kind=SourceKind.REMOTE, endpoint="https://agent.example"
                )
            }
        ),
        github.model_copy(
            update={
                "source": RepositorySource.model_construct(kind=SourceKind.PROVIDER)
            }
        ),
        _job(subfolder="services/bot"),
    ]

    for job in jobs:
        refused = _check_job(job)
        assert refused is not None
        assert refused.code == "scan_job_invalid"
        assert refused.domain is FailureDomain.PLATFORM_SYNC
        assert refused.stage is HarnessStage.UNDERSTANDING_AGENT
        assert refused.retryable is False
        assert refused.message.strip()


def test_the_scan_job_passes_the_kits_job_check() -> None:
    # Built through HarnessJob's own validation, as the helper parses the job.
    for job in (_job(), _job("archive"), _job(subfolder="")):
        assert _check_job(job) is None


def test_the_mode_settings(monkeypatch) -> None:
    assert FIND_AGENTS.name == "find_agents"
    assert FIND_AGENTS.check_job is _check_job
    assert FIND_AGENTS.work is _work
    assert inspect.iscoroutinefunction(FIND_AGENTS.work)
    # The helper reads the scan's own clock variable for its hard stop, as the scan does.
    assert FIND_AGENTS.time_limit_seconds == agent_scan.CLOCK == 1200.0
    assert FIND_AGENTS.limit_env == agent_scan.CLOCK_ENV == "ALK_SCAN_MAX_SECONDS"
    assert FIND_AGENTS.limit_margin_seconds == 600.0
    assert FIND_AGENTS.timed_out_code == "scan_hard_limit_reached"
    assert FIND_AGENTS.timed_out_retryable is False
    assert FIND_AGENTS.crashed_code == "scan_crashed"


def test_a_missing_or_empty_source_is_a_retryable_failure(tmp_path, ai) -> None:
    a_file = _write(tmp_path / "files", {"bot.py": GRAPH}) / "bot.py"
    empty = tmp_path / "empty"
    (empty / "sub").mkdir(parents=True)
    linked = tmp_path / "linked"
    linked.mkdir()
    (linked / "bot.py").symlink_to(a_file)

    for index, source in enumerate((tmp_path / "missing", a_file, empty, linked)):
        output = tmp_path / f"reading-{index}"

        assert _scan(_job(), source, output) == 1

        failure = _read(output, "failure.json")
        assert failure["code"] == "scan_source_missing"
        assert failure["domain"] == "platform_sync"
        assert failure["stage"] == "understanding_agent"
        assert failure["retryable"] is True
        assert not (output / "agents.json").exists()
    assert ai.calls == []


def test_none_when_nothing_looks_like_an_agent(tmp_path, ai) -> None:
    quiet = _write(tmp_path / "quiet", {"README.md": "# notes\n"})

    assert _scan(_job(), quiet, tmp_path / "out-quiet") == 0

    document = _agents(tmp_path / "out-quiet")
    assert (document["status"], document["agents"], document["truncated"]) == (
        "none",
        [],
        False,
    )
    assert ai.calls == []

    plain = _write(tmp_path / "plain", {"app/main.py": PLAIN})
    ai.outcome = _outcome("empty")

    assert _scan(_job(), plain, tmp_path / "out-plain") == 0

    document = _agents(tmp_path / "out-plain")
    assert (document["status"], document["agents"]) == ("none", [])
    assert len(ai.calls) == 1


def test_an_agent_only_in_a_scripts_folder_scans_to_none(tmp_path, ai) -> None:
    source = _write(
        tmp_path / "source",
        {
            "requirements.txt": "livekit-agents\n",
            "scripts/voice_agent.py": (
                "from livekit.agents import Agent, AgentSession\n"
                "session = AgentSession()\n"
            ),
        },
    )

    assert _scan(_job(), source, tmp_path / "out") == 0

    document = _agents(tmp_path / "out")
    assert (document["status"], document["agents"]) == ("none", [])


def test_the_walk_limit_before_any_agent_is_an_error(tmp_path, monkeypatch, ai) -> None:
    source = _write(tmp_path / "source", {"app/main.py": PLAIN})
    monkeypatch.setattr(
        agent_scan,
        "walk_repo",
        lambda *args, **kwargs: _walk(stopped="limit", unread_files=2),
    )

    assert _scan(_job(), source, tmp_path / "out") == 0

    document = _agents(tmp_path / "out")
    assert document["status"] == "error"
    assert document["error"]["code"] == "scan_limit_reached"
    assert document["truncated"] is True
    assert ai.calls == []


def test_the_clock_ends_in_a_file(tmp_path, monkeypatch, ai) -> None:
    # A file at the root: the source look finds it in its first folder, before any clock check, so
    # it is the walk's own clock that stops this scan.
    source = _write(
        tmp_path / "source", {"README.md": "# notes\n", "a/graph.py": GRAPH}
    )
    monkeypatch.setattr(agent_scan, "CLOCK", -1.0)

    assert _scan(_job(), source, tmp_path / "out") == 0

    document = _agents(tmp_path / "out")
    assert document["status"] == "error"
    assert document["error"]["code"] == "scan_timed_out"
    assert ai.calls == []


def test_a_clock_out_during_the_checks_lists_the_agents_unchecked(
    tmp_path, checker
) -> None:
    source = _write(tmp_path / "source", {"a/graph.py": GRAPH, "b/graph.py": GRAPH})
    checker.fail_at = 1

    assert _scan(_job(), source, tmp_path / "first") == 0

    document = _agents(tmp_path / "first")
    assert (document["status"], _entries(document)) == (
        "found",
        ["a/graph.py", "b/graph.py"],
    )
    assert document["truncated"] is True
    assert {agent["framework"]["name"] for agent in document["agents"]} == {"unknown"}
    assert {agent["confidence"] for agent in document["agents"]} == {"low"}

    checker.calls.clear()
    checker.fail_at = 2

    assert _scan(_job(), source, tmp_path / "second") == 0

    document = _agents(tmp_path / "second")
    assert (document["status"], _entries(document)) == (
        "found",
        ["a/graph.py", "b/graph.py"],
    )
    assert document["agents"][1]["framework"]["name"] == "unknown"
    assert document["truncated"] is True


def test_an_upload_gives_one_agent_at_the_root(tmp_path) -> None:
    source = _write(tmp_path / "source", {"a/graph.py": GRAPH, "b/graph.py": GRAPH})

    assert _scan(_job("archive", commit_sha=COMMIT), source, tmp_path / "upload") == 0

    document = _agents(tmp_path / "upload")
    assert document["status"] == "found"
    assert [agent["subfolder"] for agent in document["agents"]] == [""]
    assert document["truncated"] is True
    assert document["commit_sha"] is None

    assert _scan(_job(), source, tmp_path / "github") == 0

    document = _agents(tmp_path / "github")
    assert sorted(_entries(document)) == ["a/graph.py", "b/graph.py"]
    assert document["commit_sha"] == COMMIT.lower()


def test_an_upload_zipped_on_macos_is_not_truncated(tmp_path) -> None:
    source = _write(tmp_path / "source", {"agent/graph.py": GRAPH})
    (source / "agent" / "._graph.py").write_bytes(
        b"\x00\x05\x16\x07\x00\x02\x00\x00\xff\xfe"
    )

    assert _scan(_job("archive"), source, tmp_path / "upload") == 0

    document = _agents(tmp_path / "upload")
    assert document["status"] == "found"
    assert _entries(document) == ["agent/graph.py"]
    assert document["truncated"] is False


def test_an_uploads_ai_row_is_at_the_root(tmp_path, ai) -> None:
    source = _write(tmp_path / "source", {"svc/main.py": PLAIN, "svc/bot.py": PLAIN})
    ai.outcome = _outcome("pairs", [("svc", "svc/main.py"), ("svc", "svc/bot.py")])

    assert _scan(_job("archive"), source, tmp_path / "out") == 0

    document = _agents(tmp_path / "out")
    assert len(ai.calls) == 1
    assert _entries(document) == ["svc/main.py"]
    assert document["agents"][0]["subfolder"] == ""
    assert document["truncated"] is True
    assert document["commit_sha"] is None


def test_the_ai_runs_unless_an_agent_is_found_outside_side_folders(
    tmp_path, monkeypatch, ai
) -> None:
    """Agents only in test or example folders still ask the model, given the time; an agent
    outside them doesn't. The weak-sign-beside-TS/JS case has its own tests below."""
    side_only = _write(tmp_path / "side-only", SIDE_ONLY)

    monkeypatch.setattr(agent_scan, "CLOCK", 1000.0)
    assert _scan(_job(), side_only, tmp_path / "out-1000") == 0
    assert [call["seconds"] for call in ai.calls] == [600.0]
    assert "examples" not in ai.calls[0]["hints"]

    ai.calls.clear()
    monkeypatch.setattr(agent_scan, "CLOCK", 500.0)
    assert _scan(_job(), side_only, tmp_path / "out-500") == 0
    assert len(ai.calls) == 1
    # What's left after the walk, less the 180 s kept for what follows the model.
    assert 300.0 < ai.calls[0]["seconds"] <= 320.0

    ai.calls.clear()
    monkeypatch.setattr(agent_scan, "CLOCK", 300.0)
    assert _scan(_job(), side_only, tmp_path / "out-300") == 0
    assert ai.calls == []

    monkeypatch.setattr(agent_scan, "CLOCK", 1200.0)
    found = _write(tmp_path / "found", {**SIDE_ONLY, "bot/graph.py": GRAPH})
    assert _scan(_job(), found, tmp_path / "out-found") == 0
    assert ai.calls == []
    assert "bot/graph.py" in _entries(_agents(tmp_path / "out-found"))

    only_side = _write(tmp_path / "only-side", {"examples/bot.py": CLIENT})
    assert _scan(_job(), only_side, tmp_path / "out-only-side") == 0
    assert ai.calls == []


def test_hints_carry_no_path(tmp_path, monkeypatch, ai) -> None:
    walk = _walk(
        agents=(
            _candidate("examples/zebra_place/quokka_bot.py", "examples/zebra_place"),
        ),
        unread_files=3,
    )

    hints = _hints(walk)

    for word in ("zebra", "quokka", "examples", "/", ".py"):
        assert word not in hints
    assert "1" in hints and "3" in hints

    source = _write(tmp_path / "source", {"app/main.py": PLAIN})
    monkeypatch.setattr(agent_scan, "walk_repo", lambda *args, **kwargs: walk)

    assert _scan(_job(), source, tmp_path / "out") == 0

    assert ai.calls[0]["hints"] == hints


def test_side_rows_and_ai_rows_together_keep_fifty(tmp_path, checker, ai) -> None:
    files = {f"examples/bot_{index:02d}.py": CLIENT for index in range(30)}
    files.update({f"ai/bot_{index:02d}.py": PLAIN for index in range(30)})
    source = _write(tmp_path / "source", files)
    # The last pair repeats a walk entry under a different folder.
    ai.outcome = _outcome(
        "pairs",
        [("ai", f"ai/bot_{index:02d}.py") for index in range(30)]
        + [("", "examples/bot_00.py")],
    )

    assert _scan(_job(), source, tmp_path / "out") == 0

    document = _agents(tmp_path / "out")
    assert len(document["agents"]) == 50
    assert document["truncated"] is True
    repeated = [
        agent for agent in document["agents"] if agent["entry"] == "examples/bot_00.py"
    ]
    assert [agent["subfolder"] for agent in repeated] == ["examples"]
    assert AI_SENTENCE not in repeated[0]["evidence"]
    # 30 walk rows and 30 new AI rows; the repeated entry is never checked.
    assert len(checker.calls) == 60


def test_a_walk_row_beats_an_ai_row_for_the_same_entry(tmp_path, checker, ai) -> None:
    source = _write(tmp_path / "source", SIDE_ONLY)
    ai.outcome = _outcome("pairs", [("", "examples/bot.py")])

    assert _scan(_job(), source, tmp_path / "out") == 0

    document = _agents(tmp_path / "out")
    assert len(ai.calls) == 1
    assert _entries(document) == ["examples/bot.py"]
    assert document["agents"][0]["subfolder"] == "examples"
    assert AI_SENTENCE not in document["agents"][0]["evidence"]
    assert checker.calls == ["examples"]


def test_a_crash_after_the_ai_step_keeps_what_was_paid_for(
    tmp_path, monkeypatch, checker, ai
) -> None:
    source = _write(tmp_path / "source", SIDE_ONLY)
    ai.outcome = _outcome("pairs", [("app", "app/main.py")])
    checker.fail_at = 2
    checker.error = FolderCheckerBroken("the child ended")

    assert _scan(_job(), source, tmp_path / "broken-check") == 0

    document = _agents(tmp_path / "broken-check")
    assert document["status"] == "found"
    assert sorted(_entries(document)) == ["app/main.py", "examples/bot.py"]
    assert document["truncated"] is True
    paid = next(
        agent for agent in document["agents"] if agent["entry"] == "app/main.py"
    )
    assert paid["framework"]["name"] == "unknown"
    assert not (tmp_path / "broken-check" / "failure.json").exists()

    checker.fail_at, checker.calls = None, []

    def out_of_memory(*args, **kwargs):
        raise MemoryError()

    with monkeypatch.context() as patched:
        patched.setattr(agent_scan, "describe_entry", out_of_memory)

        assert _scan(_job(), source, tmp_path / "describe") == 0

    document = _agents(tmp_path / "describe")
    assert (document["status"], _entries(document)) == ("found", ["examples/bot.py"])
    assert document["truncated"] is True

    real_write = agent_scan.write_agents_json

    def refuse_found(output, body):
        if b'"status":"found"' in body:
            raise OSError("disk full")
        return real_write(output, body)

    checker.fail_at, checker.calls = 2, []
    with monkeypatch.context() as patched:
        patched.setattr(agent_scan, "write_agents_json", refuse_found)

        assert _scan(_job(), source, tmp_path / "write-fails") == 0

    document = _agents(tmp_path / "write-fails")
    assert document["status"] == "error"
    assert document["error"]["code"] == "scan_failed_after_ai"
    assert document["agents"] == []
    assert not (tmp_path / "write-fails" / "failure.json").exists()

    def refuse_all(output, body):
        raise OSError("disk full")

    checker.calls = []
    with monkeypatch.context() as patched:
        patched.setattr(agent_scan, "write_agents_json", refuse_all)

        with pytest.raises(FolderCheckerBroken):
            _scan(_job(), source, tmp_path / "nothing-writes")

    assert (tmp_path / "nothing-writes" / "cost.json").exists()


def test_an_upload_prefers_a_non_side_ai_row_to_a_side_walk_row(tmp_path, ai) -> None:
    source = _write(tmp_path / "source", SIDE_ONLY)
    ai.outcome = _outcome("pairs", [("app", "app/main.py")])

    assert _scan(_job("archive"), source, tmp_path / "out") == 0

    document = _agents(tmp_path / "out")
    assert _entries(document) == ["app/main.py"]
    assert document["agents"][0]["subfolder"] == ""
    assert document["truncated"] is True


@pytest.mark.parametrize("retryable", [False, True], ids=["refused", "retryable"])
def test_a_model_error_with_walk_rows_keeps_them(tmp_path, ai, retryable) -> None:
    ai.outcome = _outcome("model_error", retryable=retryable)
    with_rows = _write(tmp_path / "with-rows", SIDE_ONLY)

    assert _scan(_job(), with_rows, tmp_path / "out-rows") == 0

    document = _agents(tmp_path / "out-rows")
    assert (document["status"], _entries(document)) == ("found", ["examples/bot.py"])
    assert document["truncated"] is True
    assert not (tmp_path / "out-rows" / "failure.json").exists()

    without = _write(tmp_path / "without", {"app/main.py": PLAIN})

    assert _scan(_job(), without, tmp_path / "out-none") == (1 if retryable else 78)

    failure = _read(tmp_path / "out-none", "failure.json")
    assert (failure["code"], failure["retryable"]) == ("scan_model_error", retryable)
    assert not (tmp_path / "out-none" / "agents.json").exists()


def test_an_ai_row_the_clock_leaves_unchecked_is_still_written(
    tmp_path, checker, ai
) -> None:
    source = _write(tmp_path / "source", SIDE_ONLY)
    ai.outcome = _outcome("pairs", [("app", "app/main.py")])
    checker.fail_at = 2

    assert _scan(_job(), source, tmp_path / "out") == 0

    document = _agents(tmp_path / "out")
    paid = next(
        agent for agent in document["agents"] if agent["entry"] == "app/main.py"
    )
    assert paid["framework"]["name"] == "unknown"
    assert paid["confidence"] == "low"
    assert document["truncated"] is True


def test_cost_is_written_on_every_return_with_complete(
    tmp_path, monkeypatch, ai
) -> None:
    # Driven without the helper, so only the work's own `finally` can have written these.
    assert _scan(_job(), tmp_path / "missing", tmp_path / "missing-out") == 1
    assert _read(tmp_path / "missing-out", "cost.json")["complete"] is True

    found = _write(tmp_path / "found", {"a/graph.py": GRAPH})
    assert _scan(_job(), found, tmp_path / "found-out") == 0
    assert _read(tmp_path / "found-out", "cost.json")["complete"] is True

    side_only = _write(tmp_path / "side-only", SIDE_ONLY)
    during: list[bool] = []
    ai.during = lambda: during.append(
        _read(tmp_path / "turn-out", "cost.json")["complete"]
    )
    ai.outcome = _outcome("pairs", [("app", "app/main.py")], complete=False)

    assert _scan(_job(), side_only, tmp_path / "turn-out") == 0

    assert during == [False]
    assert _read(tmp_path / "turn-out", "cost.json")["complete"] is False

    ai.during = None
    ai.outcome = _outcome("forbidden")
    assert _scan(_job(), side_only, tmp_path / "forbidden-out") == 78
    assert _read(tmp_path / "forbidden-out", "cost.json")["complete"] is True

    def crash(*args, **kwargs):
        raise RuntimeError("walk broke")

    monkeypatch.setattr(agent_scan, "walk_repo", crash)
    with pytest.raises(RuntimeError):
        _scan(_job(), found, tmp_path / "crash-out")
    assert (tmp_path / "crash-out" / "cost.json").exists()


def test_a_memory_error_ends_in_a_file(tmp_path, monkeypatch, checker, ai) -> None:
    source = _write(tmp_path / "source", SIDE_ONLY)

    def out_of_memory(*args, **kwargs):
        raise MemoryError()

    monkeypatch.setattr(agent_scan, "walk_repo", out_of_memory)

    assert _scan(_job(), source, tmp_path / "out") == 0

    document = _agents(tmp_path / "out")
    assert document["status"] == "error"
    assert document["error"]["code"] == "scan_out_of_memory"
    assert checker.calls == []
    assert ai.calls == []


def test_a_broken_checker_before_the_ai_is_a_crash(tmp_path, checker, ai) -> None:
    checker.fail_at = 1
    checker.error = FolderCheckerBroken("the child could not start")

    for name, files in (("found", {"a/graph.py": GRAPH}), ("side-only", SIDE_ONLY)):
        output = tmp_path / f"out-{name}"

        assert _scan(_job(), _write(tmp_path / name, files), output) == 1

        failure = _read(output, "failure.json")
        assert (failure["code"], failure["domain"], failure["retryable"]) == (
            "scan_crashed",
            "infrastructure",
            True,
        )
        assert not (output / "agents.json").exists()
    assert ai.calls == []


@pytest.mark.parametrize(
    ("kind", "retryable", "code", "written"),
    [
        ("model_error", True, 1, ("failure", "scan_model_error", True)),
        ("model_error", False, 78, ("failure", "scan_model_error", False)),
        ("forbidden", False, 78, ("failure", "scan_model_forbidden", False)),
        ("no_answer", False, 0, ("error", "scan_ai_no_answer")),
        ("timed_out", False, 0, ("error", "scan_timed_out")),
        ("empty", False, 0, ("none",)),
    ],
)
def test_each_ai_outcome_gives_its_exit_code(
    tmp_path, ai, kind, retryable, code, written
) -> None:
    source = _write(tmp_path / "source", {"app/main.py": PLAIN})
    ai.outcome = _outcome(kind, retryable=retryable)
    output = tmp_path / "out"

    assert _scan(_job(), source, output) == code

    assert len(ai.calls) == 1
    if written[0] == "failure":
        failure = _read(output, "failure.json")
        assert (failure["code"], failure["retryable"]) == written[1:]
        assert failure["domain"] == "infrastructure"
        assert not (output / "agents.json").exists()
    else:
        document = _agents(output)
        assert document["status"] == written[0]
        if written[0] == "error":
            assert document["error"]["code"] == written[1]
        assert not (output / "failure.json").exists()


def test_every_failure_goes_through_the_helper(
    tmp_path, monkeypatch, checker, ai
) -> None:
    ran = tmp_path / "ran"
    source = _write(
        tmp_path / "source",
        {**SIDE_ONLY, "app/main.py": PLAIN + f"open({str(ran)!r}, 'w').close()\n"},
    )
    plain = _write(tmp_path / "plain", {"app/main.py": PLAIN})
    written = []
    real = agent_scan.write_reading_failure

    def recording(failure, output):
        written.append(failure)
        return real(failure, output)

    monkeypatch.setattr(agent_scan, "write_reading_failure", recording)

    def invalid(**kwargs):
        raise ScanResultInvalid("agents.too_many")

    def broken_checker():
        checker.fail_at, checker.error = 1, FolderCheckerBroken("no child")

    def bad_document(patched):
        patched.setattr(agent_scan, "finish", invalid)

    def bad_document_after_ai(patched):
        ai.outcome = _outcome("pairs", [("app", "app/main.py")])
        patched.setattr(agent_scan, "finish", invalid)

    cases = [
        (
            "missing",
            tmp_path / "missing",
            lambda patched: None,
            1,
            "scan_source_missing",
        ),
        ("broken", source, lambda patched: broken_checker(), 1, "scan_crashed"),
        (
            "retryable",
            plain,
            lambda patched: setattr(
                ai, "outcome", _outcome("model_error", retryable=True)
            ),
            1,
            "scan_model_error",
        ),
        (
            "refused",
            plain,
            lambda patched: setattr(ai, "outcome", _outcome("model_error")),
            78,
            "scan_model_error",
        ),
        (
            "forbidden",
            plain,
            lambda patched: setattr(ai, "outcome", _outcome("forbidden")),
            78,
            "scan_model_forbidden",
        ),
        ("invalid", source, bad_document, 78, "scan_result_invalid"),
        ("invalid-after-ai", source, bad_document_after_ai, 78, "scan_result_invalid"),
    ]
    for name, scanned, arrange, code, failure_code in cases:
        checker.fail_at, checker.calls = None, []
        ai.outcome = _outcome("empty")
        output = tmp_path / f"out-{name}"
        before = _tree(tmp_path, output)
        with monkeypatch.context() as patched:
            arrange(patched)

            assert _scan(_job(), scanned, output) == code

        assert written[-1].code == failure_code
        assert written[-1].stage is HarnessStage.UNDERSTANDING_AGENT
        assert written[-1].message.strip()
        failure = _read(output, "failure.json")
        assert (failure["code"], failure["stage"], failure["message"]) == (
            failure_code,
            "understanding_agent",
            written[-1].message,
        )
        assert not (output / "agents.json").exists()
        # Nothing is written outside the output folder, and the source never runs.
        assert _tree(tmp_path, output) == before

    # A scan that ends in agents.json writes it into the output folder and nowhere else.
    checker.fail_at, checker.calls = None, []
    ai.outcome = _outcome("empty")
    output = tmp_path / "out-found"
    before = _tree(tmp_path, output)

    assert _scan(_job(), source, output) == 0

    assert _agents(output)["status"] == "found"
    assert _tree(tmp_path, output) == before
    assert len(written) == len(cases)
    assert not ran.exists()


def test_a_refused_pair_in_the_kept_submit_sets_truncated(tmp_path, ai) -> None:
    source = _write(tmp_path / "source", {"app/main.py": PLAIN})

    for refused, truncated in ((0, False), (1, True)):
        ai.outcome = _outcome("pairs", [("app", "app/main.py")], refused=refused)
        output = tmp_path / f"out-{refused}"

        assert _scan(_job(), source, output) == 0

        document = _agents(output)
        assert _entries(document) == ["app/main.py"]
        assert document["truncated"] is truncated


def test_a_crash_after_the_ai_step_logs_its_trace_masked(
    tmp_path, monkeypatch, caplog, ai
) -> None:
    source = _write(tmp_path / "source", SIDE_ONLY)
    ai.outcome = _outcome("pairs", [("app", "app/main.py")])
    secret = "FAKE_SECRET_VALUE_123"
    secrets = tmp_path / "secrets.json"
    secrets.write_text(
        json.dumps({"SIMULATOR_OPENAI_API_KEY": secret}), encoding="utf-8"
    )
    monkeypatch.setattr(reading_entry, "_SECRET_FILES", (secrets,))

    def crash(*args, **kwargs):
        raise RuntimeError(f"bad value {secret}")

    monkeypatch.setattr(agent_scan, "describe_entry", crash)
    with caplog.at_level(logging.DEBUG, logger=agent_scan.logger.name):
        assert _scan(_job(), source, tmp_path / "out") == 0

    assert "failed after the model step" in caplog.text
    assert "Traceback" in caplog.text and "RuntimeError" in caplog.text
    assert secret not in caplog.text
    assert _agents(tmp_path / "out")["status"] == "found"


def test_an_uploads_crash_after_the_ai_step_still_writes_one_row(
    tmp_path, checker, ai
) -> None:
    source = _write(tmp_path / "source", {**SIDE_ONLY, "svc/bot.py": PLAIN})
    ai.outcome = _outcome("pairs", [("app", "app/main.py"), ("svc", "svc/bot.py")])
    # The walk's one side row is checked first; the AI rows' check then breaks.
    checker.fail_at = 2
    checker.error = FolderCheckerBroken("the child ended")

    assert _scan(_job("archive"), source, tmp_path / "out") == 0

    document = _agents(tmp_path / "out")
    assert len(document["agents"]) == 1
    assert _entries(document) == ["app/main.py"]
    assert document["agents"][0]["subfolder"] == ""
    assert document["truncated"] is True
    assert document["commit_sha"] is None


def test_an_upload_with_only_side_rows_keeps_the_walks_row(tmp_path, ai) -> None:
    source = _write(tmp_path / "source", {**SIDE_ONLY, "examples/other.py": PLAIN})
    ai.outcome = _outcome("pairs", [("examples", "examples/other.py")])

    assert _scan(_job("archive"), source, tmp_path / "out") == 0

    document = _agents(tmp_path / "out")
    assert len(ai.calls) == 1
    assert _entries(document) == ["examples/bot.py"]
    assert document["agents"][0]["subfolder"] == ""
    assert document["truncated"] is True


def test_hints_count_an_uploads_other_side_files(tmp_path) -> None:
    walk = _walk(
        agents=(_candidate("examples/bot.py", ""),),
        upload_others=2,
        upload_others_side=2,
        unread_files=0,
    )

    assert "agent-like files inside them: 3;" in _hints(walk)


def _beside_a_script_agent(helper: str) -> dict[str, str]:
    return {"web/src/agent.ts": SCRIPT_AGENT, "backend/judge.py": HELPERS[helper]}


@pytest.mark.parametrize("helper", sorted(HELPERS))
def test_a_script_agent_beside_a_python_model_helper_is_asked_for(
    tmp_path, ai, helper
) -> None:
    source = _write(tmp_path / "source", _beside_a_script_agent(helper))
    ai.outcome = _outcome("pairs", [("web", "web/src/agent.ts")])
    output = tmp_path / "out"

    assert _read_mode("github", source, output) == 0

    document = _agents(output)
    assert len(ai.calls) == 1
    assert document["status"] == "found"
    assert _entries(document) == ["backend/judge.py", "web/src/agent.ts"]
    assert _read(output, "cost.json")["complete"] is True


# Every suffix spelled out, so a suffix dropped from the walk's list fails its own case.
@pytest.mark.parametrize(
    "suffix", [".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs"]
)
def test_an_agent_in_any_script_suffix_beside_a_helper_is_asked_for(
    tmp_path, ai, suffix
) -> None:
    entry = f"web/agent{suffix}"
    source = _write(
        tmp_path / "source", {entry: SCRIPT_AGENT, "backend/judge.py": MODEL_HELPER}
    )
    ai.outcome = _outcome("pairs", [("web", entry)])
    output = tmp_path / "out"

    assert _read_mode("github", source, output) == 0

    assert len(ai.calls) == 1
    assert _entries(_agents(output)) == ["backend/judge.py", entry]


@pytest.mark.parametrize("helper", sorted(HELPERS))
def test_a_script_agent_the_walk_lists_keeps_the_python_helper_beside_it(
    tmp_path, ai, helper
) -> None:
    files = {
        "web/src/agent.ts": LISTED_SCRIPT_AGENT,
        "backend/judge.py": HELPERS[helper],
    }
    source = _write(tmp_path / "source", files)
    output = tmp_path / "out"

    assert _read_mode("github", source, output) == 0

    document = _agents(output)
    assert ai.calls == []
    assert sorted(_entries(document)) == ["backend/judge.py", "web/src/agent.ts"]


def test_built_vendored_and_config_scripts_do_not_ask_for_the_model(
    tmp_path, ai
) -> None:
    scripts = {
        "tailwind.config.js": False,
        "eslint.config.mjs": False,
        "vite.config.ts": False,
        "static/js/jquery.min.js": False,
        "web/app.min.js": False,
        "frontend/dist/assets/index-3f9a.js": False,
        "web/build/main.js": False,
        "web/vendor/lib.js": False,
        "types/env.d.ts": False,
        "types/env.d.mts": False,
        "web/src/agent.ts": True,
    }
    for script, asks in scripts.items():
        shape = script.replace("/", "_")
        source = _write(
            tmp_path / shape, {"app/main.py": CLIENT, script: "export {};\n"}
        )
        output = tmp_path / f"out-{shape}"
        ai.calls.clear()

        assert _read_mode("github", source, output) == 0, script

        assert len(ai.calls) == (1 if asks else 0), script
        assert _entries(_agents(output)) == ["app/main.py"], script


def test_the_model_is_not_asked_past_a_helper_without_a_script_agent_beside_it(
    tmp_path, ai
) -> None:
    shapes = {
        "no_script": ({"backend/judge.py": MODEL_HELPER}, "backend/judge.py"),
        "beside_a_framework_agent": (
            {"web/src/agent.ts": SCRIPT_AGENT, "bot/graph.py": GRAPH},
            "bot/graph.py",
        ),
        "script_only_in_a_side_folder": (
            {"examples/web/agent.ts": SCRIPT_AGENT, "backend/judge.py": MODEL_HELPER},
            "backend/judge.py",
        ),
    }
    for shape, (files, entry) in shapes.items():
        source = _write(tmp_path / shape, files)
        output = tmp_path / f"out-{shape}"

        assert _read_mode("github", source, output) == 0, shape

        document = _agents(output)
        assert ai.calls == [], shape
        assert _entries(document) == [entry], shape
        assert _read(output, "cost.json")["complete"] is True, shape


@pytest.mark.parametrize("helper", sorted(HELPERS))
def test_an_upload_prefers_the_models_row_to_a_python_model_helper(
    tmp_path, ai, helper
) -> None:
    source = _write(tmp_path / "source", _beside_a_script_agent(helper))
    ai.outcome = _outcome("pairs", [("web", "web/src/agent.ts")])
    output = tmp_path / "out"

    assert _read_mode("archive", source, output) == 0

    document = _agents(output)
    assert len(ai.calls) == 1
    assert _entries(document) == ["web/src/agent.ts"]
    assert document["agents"][0]["subfolder"] == ""
    assert document["truncated"] is True


def test_an_uploads_model_row_in_a_side_folder_loses_to_a_python_client(
    tmp_path, ai
) -> None:
    source = _write(
        tmp_path / "source",
        {**_beside_a_script_agent("client"), "examples/agent.ts": SCRIPT_AGENT},
    )
    ai.outcome = _outcome("pairs", [("examples", "examples/agent.ts")])
    output = tmp_path / "out"

    assert _read_mode("archive", source, output) == 0

    document = _agents(output)
    assert len(ai.calls) == 1
    assert _entries(document) == ["backend/judge.py"]
    assert document["truncated"] is True


@pytest.mark.parametrize("helper", sorted(HELPERS))
def test_hints_count_the_model_helpers_outside_side_folders(
    tmp_path, ai, helper
) -> None:
    source = _write(
        # A framework agent, so the side row stays beside the helper outside side folders.
        tmp_path / "source",
        {**_beside_a_script_agent(helper), "examples/bot.py": GRAPH},
    )

    assert _read_mode("github", source, tmp_path / "out") == 0

    hints = ai.calls[0]["hints"]
    assert "agent-like files inside them: 1;" in hints
    assert "files outside them that only call a model: 1;" in hints
    for word in ("judge", "backend", "web", "/", ".py"):
        assert word not in hints


def test_an_uploads_hints_count_each_unlisted_file_where_it_sits(tmp_path, ai) -> None:
    files = {
        "a/one.py": CLIENT,
        "b/two.py": CLIENT,
        "c/three.py": MODEL_HELPER,
        "examples/four.py": GRAPH,
        "web/agent.ts": SCRIPT_AGENT,
    }
    source = _write(tmp_path / "source", files)

    assert _read_mode("archive", source, tmp_path / "out") == 0

    hints = ai.calls[0]["hints"]
    assert "agent-like files inside them: 1;" in hints
    assert "files outside them that only call a model: 3;" in hints


def test_the_models_rows_are_kept_beside_fifty_helpers(tmp_path, checker, ai) -> None:
    fifty = {f"p{index:02d}/main.py": CLIENT for index in range(50)}
    forty_seven = {f"p{index:02d}/main.py": CLIENT for index in range(47)}
    scripts = {f"web{index}/agent.ts": SCRIPT_AGENT for index in range(5)}
    # Each helper in a folder of its own, so every walk row is `medium` and every model row
    # `low`: by confidence alone, the cap would drop the model's rows.
    shapes = {
        "fifty_and_one": (
            {**fifty, "web0/agent.ts": SCRIPT_AGENT},
            [("web0", "web0/agent.ts")],
            ["web0/agent.ts"],
        ),
        "forty_seven_and_five": (
            {**forty_seven, **scripts},
            [(f"web{index}", f"web{index}/agent.ts") for index in range(5)],
            sorted(scripts),
        ),
        # A model row inside a side folder keeps its place behind every walk row.
        "fifty_and_one_in_a_side_folder": (
            {**fifty, "web0/agent.ts": SCRIPT_AGENT, "examples/agent.ts": SCRIPT_AGENT},
            [("examples", "examples/agent.ts")],
            [],
        ),
    }
    for shape, (files, pairs, kept) in shapes.items():
        source = _write(tmp_path / shape, files)
        output = tmp_path / f"out-{shape}"
        ai.calls.clear()
        ai.outcome = _outcome("pairs", pairs)

        assert _read_mode("github", source, output) == 0, shape

        document = _agents(output)
        written = _entries(document)
        assert len(ai.calls) == 1, shape
        assert len(written) == 50, shape
        assert [entry for entry in written if not entry.startswith("p")] == kept, shape
        assert document["truncated"] is True, shape


def test_the_models_row_beside_fifty_helpers_survives_a_crash_after_the_model(
    tmp_path, checker, ai
) -> None:
    files = {f"p{index:02d}/main.py": CLIENT for index in range(50)}
    source = _write(tmp_path / "source", {**files, "web/agent.ts": SCRIPT_AGENT})
    ai.outcome = _outcome("pairs", [("web", "web/agent.ts")])
    # The walk's fifty checks pass; the model row's check crashes.
    checker.fail_at, checker.error = 51, RuntimeError("the checker broke")
    output = tmp_path / "out"

    assert _read_mode("github", source, output) == 0

    document = _agents(output)
    assert len(ai.calls) == 1
    assert "web/agent.ts" in _entries(document)
    assert len(document["agents"]) == 50
    assert document["truncated"] is True


def test_a_langchain_chat_model_needs_no_ai_step(tmp_path, ai) -> None:
    example = (
        Path(__file__).parents[2] / "examples" / "frameworks" / "langchain_agent.py"
    )
    source = tmp_path / "source"
    source.mkdir()
    shutil.copyfile(example, source / "langchain_agent.py")

    assert _scan(_job(), source, tmp_path / "out") == 0

    document = _agents(tmp_path / "out")
    assert ai.calls == []
    assert document["status"] == "found"
    assert _entries(document) == ["langchain_agent.py"]
    assert document["agents"][0]["confidence"] == "low"


def test_every_hazard_look_gets_the_scans_one_memo_and_its_deadline(
    tmp_path, monkeypatch, ai
) -> None:
    source = _write(tmp_path / "source", {**SIDE_ONLY, "web/main.py": PLAIN})
    ai.outcome = _outcome("pairs", [("app", "app/main.py"), ("web", "web/main.py")])
    looks: list[tuple[str, float, object]] = []
    real = scan_walk.build_hazard

    # The real defaults, so a call that leaves a keyword out is recorded with the default.
    def recording(
        source, subfolder, *, deadline=math.inf, clock=time.monotonic, hazards=None
    ):
        looks.append((subfolder, deadline, hazards))
        return real(source, subfolder, deadline=deadline, clock=clock, hazards=hazards)

    monkeypatch.setattr(scan_walk, "build_hazard", recording)
    start = time.monotonic()

    assert _scan(_job(), source, tmp_path / "out") == 0

    end = time.monotonic()
    assert len(ai.calls) == 1
    # The walk's side row first, then each row the model found.
    assert [subfolder for subfolder, _, _ in looks] == ["examples", "app", "web"]
    memo = looks[0][2]
    assert isinstance(memo, dict)
    assert all(hazards is memo for _, _, hazards in looks)
    deadlines = {deadline for _, deadline, _ in looks}
    assert len(deadlines) == 1
    [deadline] = deadlines
    assert start + agent_scan.CLOCK <= deadline <= end + agent_scan.CLOCK


def test_a_file_with_a_chat_model_and_a_client_is_a_low_model_row(
    tmp_path, checker, ai
) -> None:
    source = _write(
        tmp_path / "source",
        {
            "bot.py": (
                "from langchain_openai import ChatOpenAI\n"
                "from openai import OpenAI\n"
                "\n"
                "ChatOpenAI()\n"
                "OpenAI()\n"
            )
        },
    )
    checker.name = "langchain"

    assert _scan(_job(), source, tmp_path / "out") == 0

    document = _agents(tmp_path / "out")
    assert ai.calls == []
    [agent] = document["agents"]
    assert agent["confidence"] == "low"
    assert (
        "Calls a chat model through LangChain in bot.py, line 4." in agent["evidence"]
    )
    assert "Creates a client for openai in bot.py, line 5." in agent["evidence"]


def test_an_agent_at_a_path_the_platform_cannot_carry_is_never_reported_as_none(
    tmp_path, ai
) -> None:
    """The vercel/ai-chatbot run: the model found ``app/(chat)/api/chat/route.ts`` and every
    submit was refused, which used to be written as a whole list with no agents."""
    source = _write(tmp_path / "source", {"app/main.py": PLAIN})

    ai.outcome = _outcome("empty", uncarried=1)
    assert _scan(_job(), source, tmp_path / "out-empty") == 0
    document = _agents(tmp_path / "out-empty")
    assert document["agents"] == []
    assert document["truncated"] is True
    assert document["error"]["code"] == "agent_path_unsupported"

    ai.outcome = _outcome("pairs", [("app", "app/main.py")], uncarried=1)
    assert _scan(_job(), source, tmp_path / "out-pairs") == 0
    document = _agents(tmp_path / "out-pairs")
    assert _entries(document) == ["app/main.py"]
    assert document["truncated"] is True
    assert document["error"] is None


@pytest.mark.parametrize("step", ["run", "result"])
def test_a_fault_in_the_walk_is_a_crash_not_a_big_repository(
    tmp_path, monkeypatch, ai, step
) -> None:
    """A bug in the walk must not be told to the person as "the repository is too large"."""
    source = _write(tmp_path / "source", {"app/graph.py": GRAPH})

    def broken(*args, **kwargs):
        raise KeyError("a fault in the kit")

    monkeypatch.setattr(scan_walk._Walk, step, broken)
    output = tmp_path / "out"

    assert _read_mode("github", source, output) == 1

    failure = _read(output, "failure.json")
    assert (failure["code"], failure["retryable"]) == ("scan_crashed", True)
    assert not (output / "agents.json").exists()
    assert len(ai.calls) == 0


def test_the_scan_reads_its_clock_variable_when_it_starts(
    tmp_path, monkeypatch, ai
) -> None:
    """The helper's hard stop and the scan's own clock read ALK_SCAN_MAX_SECONDS at the same
    moment, so a shorter clock set at run time ends the scan in its own file."""
    source = _write(tmp_path / "source", {"a/graph.py": GRAPH})
    monkeypatch.setattr(agent_scan, "CLOCK", 1200.0)
    monkeypatch.setenv("ALK_SCAN_MAX_SECONDS", "0.000001")

    assert _scan(_job(), source, tmp_path / "out") == 0

    assert _agents(tmp_path / "out")["error"]["code"] == "scan_timed_out"
    assert ai.calls == []


def test_every_scan_logger_masks_secrets() -> None:
    from fi.alk.harness import scan_ai, scan_folders
    from fi.alk.harness.reading_entry import MaskSecrets

    for module in (agent_scan, scan_walk, scan_folders, scan_ai):
        assert any(isinstance(f, MaskSecrets) for f in module.logger.filters), (
            module.__name__
        )


def test_the_model_steps_limit_is_read_when_it_is_asked(
    tmp_path, monkeypatch, ai
) -> None:
    source = _write(tmp_path / "source", SIDE_ONLY)
    monkeypatch.setenv(agent_scan.AI_ENV, "100")

    assert _scan(_job(), source, tmp_path / "out") == 0

    assert [call["seconds"] for call in ai.calls] == [100.0]


# The source look's bound (TH-9525). Every bound is worked out here from the paths each test builds,
# at the contract's cost (four bytes a character unless the path is ASCII, plus 120), never fixed,
# and never by calling the code under test.


def _cost(path: Path | str) -> int:
    text = os.fspath(path)
    return (1 if text.isascii() else 4) * len(text) + 120


def _allocated(size: int) -> int:
    """The block a request of ``size`` gets on the Linux sandbox: pymalloc's 16-byte classes up to
    512, then glibc's malloc (an 8-byte header, 16-byte alignment). Kept apart from the code's own
    cost (as in test_scan_walk.py)."""
    if size <= 512:
        return max(16, (size + 15) // 16 * 16)
    return max(32, (size + 8 + 15) // 16 * 16)


def _empty_folders(top: Path, names: list[str]) -> list[Path]:
    made = []
    for name in names:
        (top / name).mkdir(parents=True)
        made.append(top / name)
    return made


def _broom(top: Path, depth: int, siblings: int) -> list[Path]:
    """A chain ``depth`` folders deep with ``siblings`` empty folders beside each chain folder, and no
    file anywhere. Every folder it made, in no particular order."""
    made, folder = [], top
    for level in range(depth):
        made += _empty_folders(
            folder, [f"s{level:02}_{index:03}" for index in range(siblings)]
        )
        folder = folder / f"a{level:02}"
        folder.mkdir(parents=True)
        made.append(folder)
    return made


def _padded(base: Path, length: int) -> Path:
    left = length - len(os.fspath(base)) - 1
    if left < 1:
        pytest.skip("this machine's tmp_path is too long to pad")
    parts = []
    while left > 201:
        parts.append("p" * 200)
        left -= 201
    parts.append("p" * left)
    top = base.joinpath(*parts)
    assert len(os.fspath(top)) == length
    top.mkdir(parents=True)
    return top


class _Listing:
    """Stands in for one ``os.scandir`` call: the real entries, in an order the test picks, and a
    look at the caller's list of folders still to visit at each entry."""

    def __init__(self, real, path, *, order, watch) -> None:
        with real(path) as entries:
            self._entries = order(list(entries)) if order else list(entries)
        self._watch = watch
        self._at = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> None:
        return None

    def __iter__(self):
        return self

    def __next__(self):
        if self._watch is not None:
            # By name, so a rename of the loop's own list fails here rather than checking nothing.
            caller = sys._getframe(1).f_locals
            self._watch(caller["stack"], caller["held"])
        if self._at >= len(self._entries):
            raise StopIteration
        self._at += 1
        return self._entries[self._at - 1]


def _wrap_scandir(monkeypatch, *, order=None, watch=None, calls=None) -> None:
    real = os.scandir

    def listing(path):
        if calls is not None:
            calls.append(os.fspath(path))
        return _Listing(real, path, order=order, watch=watch)

    monkeypatch.setattr(agent_scan.os, "scandir", listing)


def _held(stack: list[str]) -> int:
    return sum(_allocated(sys.getsizeof(path)) + 8 for path in stack)


def test_a_file_beside_many_folders_is_found(tmp_path, monkeypatch) -> None:
    folders = _empty_folders(
        tmp_path / "src", [f"folder_{index:04}" for index in range(2_000)]
    )
    _write(tmp_path / "src", {"README.md": "# notes\n"})
    bound = sum(_cost(folder) for folder in folders) // 4
    monkeypatch.setattr(agent_scan, "_LOOK_HELD", bound)
    # The folders come first in the listing, so the bound is passed before the file is seen.
    _wrap_scandir(
        monkeypatch, order=lambda entries: sorted(entries, key=lambda e: not e.is_dir())
    )

    word, _, held = agent_scan._look(
        tmp_path / "src", deadline=math.inf, clock=time.monotonic
    )

    assert word == "file"
    assert held > bound


@pytest.mark.parametrize("shape", ["nested", "flat"])
def test_a_tree_of_empty_folders_past_the_bound_is_the_limit(
    tmp_path, monkeypatch, ai, shape
) -> None:
    source = tmp_path / "src"
    if shape == "nested":
        folders = _broom(source, 30, 40)
    else:
        folders = _empty_folders(
            source, [f"folder_{index:04}" for index in range(5_000)]
        )
    bound = sum(_cost(folder) for folder in folders) // 4
    monkeypatch.setattr(agent_scan, "_LOOK_HELD", bound)

    assert _scan(_job(), source, tmp_path / "out") == 0

    document = _agents(tmp_path / "out")
    assert (document["status"], document["agents"], document["truncated"]) == (
        "error",
        [],
        False,
    )
    assert document["error"]["code"] == "scan_limit_reached"
    assert ai.calls == []


def test_a_flat_folder_is_held_to_the_bound_partway_through(
    tmp_path, monkeypatch
) -> None:
    source = tmp_path / "src"
    folders = _empty_folders(source, [f"folder_{index:04}" for index in range(5_000)])
    bound = sum(_cost(folder) for folder in folders) // 4
    monkeypatch.setattr(agent_scan, "_LOOK_HELD", bound)
    most: list[int] = [0]
    _wrap_scandir(
        monkeypatch,
        watch=lambda stack, held: most.__setitem__(0, max(most[0], len(stack))),
    )

    word, _, _ = agent_scan._look(source, deadline=math.inf, clock=time.monotonic)

    assert word == "limit"
    assert most[0] > 0
    # The list stops growing at the bound, a quarter of the folders, not at the folder's end.
    one = max(_cost(folder) for folder in folders)
    assert most[0] <= bound // min(_cost(folder) for folder in folders) + 1
    assert most[0] * one < sum(_cost(folder) for folder in folders)


def test_a_deep_chain_with_its_file_at_the_bottom_is_found(
    tmp_path, monkeypatch
) -> None:
    folder = tmp_path / "src"
    for _ in range(60):
        folder = folder / "d"
    _write(folder, {"notes.txt": "x\n"})
    # A list that takes each folder off as it moves in holds one folder at a time; a running total of
    # every folder taken on passes three times the deepest one's cost long before the bottom.
    monkeypatch.setattr(agent_scan, "_LOOK_HELD", 3 * _cost(folder))

    word, _, _ = agent_scan._look(
        tmp_path / "src", deadline=math.inf, clock=time.monotonic
    )

    assert word == "file"


def test_a_link_to_a_folder_with_a_file_is_not_followed(tmp_path) -> None:
    outside = _write(tmp_path / "outside", {"bot.py": GRAPH})
    source = tmp_path / "src"
    source.mkdir()
    (source / "linked").symlink_to(outside, target_is_directory=True)

    assert _scan(_job(), source, tmp_path / "out") == 1
    assert _read(tmp_path / "out", "failure.json")["code"] == "scan_source_missing"


def test_the_look_watches_the_clock(tmp_path, monkeypatch, ai) -> None:
    source = tmp_path / "src"
    _empty_folders(source, [f"folder_{index:03}" for index in range(200)])
    monkeypatch.setenv(agent_scan.CLOCK_ENV, "0.000001")

    assert _scan(_job(), source, tmp_path / "out") == 0

    document = _agents(tmp_path / "out")
    assert (document["status"], document["agents"]) == ("error", [])
    assert document["error"]["code"] == "scan_timed_out"
    assert ai.calls == []


def test_an_empty_source_is_missing_however_little_time_is_left(
    tmp_path, monkeypatch
) -> None:
    """The clock is read only after the source's own folder, so a source with nothing in it is missing,
    not out of time."""
    (tmp_path / "src").mkdir()
    monkeypatch.setenv(agent_scan.CLOCK_ENV, "0.000001")

    assert _scan(_job(), tmp_path / "src", tmp_path / "out") == 1
    assert _read(tmp_path / "out", "failure.json")["code"] == "scan_source_missing"


def test_an_unreadable_folder_is_passed_over(tmp_path) -> None:
    if os.geteuid() == 0:
        pytest.skip("root reads a mode-000 folder")
    source = tmp_path / "src"
    locked = source / "a_locked"
    locked.mkdir(parents=True)
    _write(source, {"z_folder/notes.txt": "x\n"})
    locked.chmod(0)
    try:
        word, _, _ = agent_scan._look(source, deadline=math.inf, clock=time.monotonic)
    finally:
        locked.chmod(stat.S_IRWXU)

    assert word == "file"


_TOPS = {"ascii": None, "long": 400, "wide": -1}


@pytest.mark.parametrize("top", list(_TOPS))
def test_the_looks_list_never_passes_its_bound(tmp_path, monkeypatch, top) -> None:
    if _TOPS[top] is None:
        source = tmp_path / "src"
    elif _TOPS[top] < 0:
        source = tmp_path / "\U0001d400src"
    else:
        source = _padded(tmp_path / "src", _TOPS[top])
    folders = _broom(source, 20, 40)
    # A third of the broom at one byte a character, so it is reached however the width is counted.
    bound = sum(len(os.fspath(folder)) + 120 for folder in folders) // 3
    monkeypatch.setattr(agent_scan, "_LOOK_HELD", bound)
    most = [0]
    _wrap_scandir(
        monkeypatch,
        watch=lambda stack, held: most.__setitem__(0, max(most[0], _held(stack))),
    )

    word, _, _ = agent_scan._look(source, deadline=math.inf, clock=time.monotonic)

    assert word == "limit"
    assert most[0] > 0
    assert most[0] <= bound + max(_cost(folder) for folder in folders), (most[0], bound)


def test_the_look_takes_folders_in_name_order(tmp_path, monkeypatch) -> None:
    """Depth first, in name order: only the folders a folder adds are sorted, so a sibling whose name
    sorts before "/" (such as "a-x" or "a.b") still waits until "a"'s own subtree is done."""
    source = tmp_path / "src"
    names = ("m", "c", "a.b", "x", "a", "q", "a-x", "b")
    for name in names:
        for child in ("z", "k", "e"):
            (source / name / child).mkdir(parents=True)
    calls: list[str] = []
    _wrap_scandir(
        monkeypatch, order=lambda entries: list(reversed(entries)), calls=calls
    )

    word, _, _ = agent_scan._look(source, deadline=math.inf, clock=time.monotonic)

    assert word == "none"
    below = [os.path.relpath(path, source) for path in calls]
    expected = ["."]
    for name in sorted(names):
        expected += [name] + [
            os.path.join(name, child) for child in sorted(("z", "k", "e"))
        ]
    assert below == expected


def test_the_looks_bound_has_its_real_value() -> None:
    assert agent_scan._LOOK_HELD == 67_108_864


def test_the_looks_count_is_exactly_what_its_list_holds(tmp_path, monkeypatch) -> None:
    """At every entry read, the look's count equals the cost of every folder on its list: a deep
    branching tree taken first, so folders come on and go off, then a wide folder."""
    source = tmp_path / "src"
    level = [source / "a"]
    for _ in range(6):
        level = [folder / name for folder in level for name in ("l", "r")]
    for folder in level:
        folder.mkdir(parents=True)
    _empty_folders(source / "w", [f"folder_{index:03}" for index in range(300)])
    checked = [0]

    def exact(stack, held):
        assert held == sum(_cost(path) for path in stack), (held, len(stack))
        checked[0] += 1

    _wrap_scandir(monkeypatch, watch=exact)

    word, _, held = agent_scan._look(source, deadline=math.inf, clock=time.monotonic)

    assert word == "none"
    assert held == 0
    assert checked[0] > 400


def test_an_entry_that_cannot_be_looked_at_is_passed_over(
    tmp_path, monkeypatch
) -> None:
    source = _write(tmp_path / "src", {"gone.txt": "x\n", "real.txt": "x\n"})

    def gone_first(entries):
        # Listed, then removed before the look can lstat it, ahead of a real file.
        (source / "gone.txt").unlink()
        return sorted(entries, key=lambda entry: entry.name != "gone.txt")

    _wrap_scandir(monkeypatch, order=gone_first)

    word, _, _ = agent_scan._look(source, deadline=math.inf, clock=time.monotonic)

    assert word == "file"


def test_the_clock_is_first_read_after_the_sources_own_folder(tmp_path) -> None:
    (tmp_path / "src" / "only").mkdir(parents=True)

    word, folders, _ = agent_scan._look(
        tmp_path / "src", deadline=0.0, clock=lambda: 1.0
    )

    assert (word, folders) == ("clock", 1)


def test_the_clock_is_read_inside_a_huge_folder(tmp_path) -> None:
    """One folder of 5,000 empty folders, past the deadline: the look stops partway through that
    folder's listing, not after reading all of it."""
    source = tmp_path / "src"
    folders = _empty_folders(source, [f"f{index:05}" for index in range(5_000)])
    whole = _cost(str(source)) + sum(_cost(folder) for folder in folders)

    word, read, held = agent_scan._look(source, deadline=0.0, clock=lambda: 1.0)

    assert (word, read) == ("clock", 1)
    # Read at the 4,096th entry, after 4,095 folders were taken on: where and how often.
    assert held == (agent_scan._LOOK_CLOCK_EVERY - 1) * _cost(folders[0]) < whole


def test_the_clock_is_read_inside_a_huge_folder_of_links(tmp_path, monkeypatch) -> None:
    """Links are entries too: 5,000 dangling links past the deadline stop at the clock without
    each being looked at."""
    source = tmp_path / "src"
    source.mkdir()
    for index in range(5_000):
        os.symlink("nowhere", source / f"l{index:05}")
    calls = [0]
    real = os.lstat

    def counted(path, *args, **kwargs):
        calls[0] += 1
        return real(path, *args, **kwargs)

    monkeypatch.setattr(agent_scan.os, "lstat", counted)

    word, read, _ = agent_scan._look(source, deadline=0.0, clock=lambda: 1.0)

    assert (word, read) == ("clock", 1)
    assert calls[0] < agent_scan._LOOK_CLOCK_EVERY


def test_the_clock_is_read_inside_a_huge_folder_past_the_bound(
    tmp_path, monkeypatch
) -> None:
    """Past the bound the read goes on for a regular file; the clock still stops it."""
    source = tmp_path / "src"
    folders = _empty_folders(source, [f"f{index:05}" for index in range(5_000)])
    monkeypatch.setattr(agent_scan, "_LOOK_HELD", 50 * _cost(folders[0]))

    word, read, held = agent_scan._look(source, deadline=0.0, clock=lambda: 1.0)

    assert (word, read) == ("clock", 1)
    assert held > agent_scan._LOOK_HELD


def test_the_look_says_why_it_stopped_in_one_line_of_counts(
    tmp_path, monkeypatch, caplog
) -> None:
    source = tmp_path / "src"
    folders = _empty_folders(source, [f"folder_{index:03}" for index in range(200)])
    monkeypatch.setattr(
        agent_scan, "_LOOK_HELD", sum(_cost(folder) for folder in folders) // 4
    )

    with caplog.at_level(logging.INFO, logger=agent_scan.logger.name):
        assert _scan(_job(), source, tmp_path / "out") == 0

    lines = [
        record
        for record in caplog.records
        if "the source look stopped" in record.getMessage()
    ]
    assert len(lines) == 1 and lines[0].levelno == logging.INFO
    assert "stopped=limit" in lines[0].getMessage()
    assert os.fspath(source) not in lines[0].getMessage()


UNCLEAR_AGENT = GRAPH + "import os\nos.environ['DB_URL']\nos.getenv('MAYBE_KEY')\n"


def test_a_forbidden_find_step_asks_no_model_about_settings(
    tmp_path, ai, env_ai
) -> None:
    source = _write(
        tmp_path / "source",
        {
            "app/main.py": PLAIN,
            "examples/bot.py": CLIENT + "import os\nos.getenv('MAYBE_KEY')\n",
        },
    )
    ai.outcome = _outcome("forbidden")
    output = tmp_path / "out"

    assert _scan(_job(), source, output) == 78

    assert env_ai.calls == []
    assert _read(output, "failure.json")["code"] == "scan_model_forbidden"
    assert not (output / "agents.json").exists()


@pytest.mark.parametrize("asks_the_find_step", [False, True])
def test_a_forbidden_settings_model_stops_the_scan_as_the_find_step_does(
    tmp_path, ai, env_ai, asks_the_find_step
) -> None:
    files = (
        {"app/main.py": PLAIN, "examples/bot.py": UNCLEAR_AGENT}
        if asks_the_find_step
        else {"agent.py": UNCLEAR_AGENT}
    )
    source = _write(tmp_path / "source", files)
    env_ai.outcome = EnvAiOutcome({}, complete=True, forbidden=True)
    output = tmp_path / "out"

    assert _scan(_job(), source, output) == 78

    assert len(env_ai.calls) == 1
    assert len(ai.calls) == int(asks_the_find_step)
    failure = _read(output, "failure.json")
    assert (failure["code"], failure["retryable"]) == ("scan_model_forbidden", False)
    assert not (output / "agents.json").exists()


def test_a_settings_model_that_crashes_marks_the_cost_incomplete(
    tmp_path, monkeypatch
) -> None:
    source = _write(tmp_path / "source", {"agent.py": UNCLEAR_AGENT})
    output = tmp_path / "out"

    async def crash(source, rows, *, seconds, on_turn_end):
        on_turn_end()
        raise RuntimeError("the second batch broke")

    monkeypatch.setattr(agent_scan, "classify_required_envs", crash)

    assert _scan(_job(), source, output) == 0

    document = _agents(output)
    assert document["agents"][0]["required_env_names"] == ["DB_URL"]
    assert _read(output, "cost.json")["complete"] is False


def test_the_settings_model_is_asked_only_about_the_rows_the_document_keeps(
    tmp_path, env_ai
) -> None:
    def row(index: int) -> Row:
        candidate = Candidate(
            entry=f"a{index:02d}/agent.py",
            subfolder=f"a{index:02d}",
            sign="framework",
            side=False,
            builds=("langgraph",),
            build_may_stop="",
            partial=False,
            env_names=("MAYBE_KEY",),
            tools=0,
            prompt_files=0,
            evidence=(),
            env_reads=(("MAYBE_KEY", "unclear", f"a{index:02d}/agent.py", 2),),
        )
        return Row(
            candidate,
            {"name": "langgraph", "version": None, "label": None},
            True,
            False,
        )

    scan = agent_scan._Scan(upload=False, walk_rows=[row(index) for index in range(60)])

    asyncio.run(
        agent_scan._enrich_required_envs(
            tmp_path, tmp_path, scan, deadline=math.inf, clock=lambda: 0.0
        )
    )

    [call] = env_ai.calls
    assert len(call["entries"]) == MAX_AGENTS


def test_upload_scan_recognises_recruiting_screener_langchain_js_without_ai(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ai: FakeAi
) -> None:
    """End-to-end upload scan reproducing the LangChain.js / LangGraph.js recruiting screener."""
    monkeypatch.setattr(agent_scan, "FolderChecker", scan_folders.FolderChecker)
    source = _write(
        tmp_path / "recruiting-screener-langchain",
        {
            "package.json": json.dumps(
                {
                    "name": "recruiting-screener-langchain",
                    "type": "module",
                    "main": "dist/main.js",
                    "scripts": {"start": "node dist/main.js"},
                    "dependencies": {
                        "@langchain/core": "^0.3.42",
                        "@langchain/langgraph": "^0.2.57",
                        "@langchain/openai": "^0.5.0",
                        "@traceai/fi-core": "^1.4.1",
                        "@traceai/langchain": "^1.4.1",
                        "zod": "^3.24.2",
                    },
                }
            ),
            "Dockerfile": "FROM node:22-slim\nCMD [\"npm\", \"start\"]\n",
            ".env.example": (
                "AGENTCC_MODEL=gpt-4o-mini\n"
                "AGENTCC_API_KEY=\n"
                "AGENTCC_BASE_URL=\n"
                "UNUSED_DOC_ONLY=ignore_me\n"
                "HARNESS_OBSERVABILITY_API_KEY=\n"
                "FI_API_KEY=\n"
                "NODE_OPTIONS=--max-old-space-size=4096\n"
            ),
            "scripts/check_fixtures.py": "import json\nprint(json.dumps({'ok': True}))\n",
            "src/main.ts": (
                "import { loadConfig } from './config.js';\n"
                "import { initTracing } from './tracing.js';\n"
                "import { buildScreenerGraph } from './graph.js';\n"
                "export async function start() {\n"
                "  const config = loadConfig(process.env);\n"
                "  await initTracing();\n"
                "  return buildScreenerGraph(config);\n"
                "}\n"
            ),
            "src/index.ts": "export { buildScreenerGraph } from './graph.js';\n",
            "src/config.ts": (
                "export interface AppConfig {\n"
                "  model: string;\n"
                "  apiKey: string;\n"
                "  baseUrl?: string;\n"
                "}\n"
                "export function loadConfig(env: Record<string, string | undefined>): AppConfig {\n"
                "  const model = env.AGENTCC_MODEL?.trim() || 'gpt-4o-mini';\n"
                "  const apiKey = env.AGENTCC_API_KEY?.trim();\n"
                "  if (!apiKey) {\n"
                "    throw new Error('AGENTCC_API_KEY is required');\n"
                "  }\n"
                "  const baseUrl = env.AGENTCC_BASE_URL?.trim() || undefined;\n"
                "  return { model, apiKey, baseUrl };\n"
                "}\n"
            ),
            "src/tracing.ts": (
                "export async function initTracing() {\n"
                "  const { register } = await import('@traceai/fi-core');\n"
                "  const { LangChainInstrumentation } = await import('@traceai/langchain');\n"
                "  const provider = register({ projectName: 'recruiting-screener' });\n"
                "  new LangChainInstrumentation().manuallyInstrument({ provider });\n"
                "}\n"
            ),
            "src/graph.ts": (
                "import { StateGraph, Annotation } from '@langchain/langgraph';\n"
                "import { ToolNode } from '@langchain/langgraph/prebuilt';\n"
                "import { ChatOpenAI } from '@langchain/openai';\n"
                "import type { AppConfig } from './config.js';\n"
                "import { ALL_TOOLS } from './tools.js';\n"
                "const ScreenerState = Annotation.Root({ messages: Annotation<any[]>() });\n"
                "export function buildScreenerGraph(config: AppConfig) {\n"
                "  const llm = new ChatOpenAI({\n"
                "    model: config.model,\n"
                "    apiKey: config.apiKey,\n"
                "    configuration: { baseURL: config.baseUrl },\n"
                "  }).bindTools(ALL_TOOLS);\n"
                "  const toolNode = new ToolNode(ALL_TOOLS);\n"
                "  return new StateGraph<typeof ScreenerState.State>(ScreenerState)\n"
                "    .addNode('intake', async (s) => s)\n"
                "    .addNode('parse_resume', async (s) => s)\n"
                "    .addNode('score_skills', async (s) => s)\n"
                "    .addNode('verify_refs', async (s) => s)\n"
                "    .addNode('agent', async () => llm.invoke([]))\n"
                "    .addNode('tools', toolNode)\n"
                "    .addNode('summarize', async (s) => s)\n"
                "    .compile();\n"
                "}\n"
            ),
            "src/tools.ts": (
                "import { tool } from '@langchain/core/tools';\n"
                "import { z } from 'zod';\n"
                "export const searchJobs = tool(async ({ q }) => q, { name: 'search_jobs', schema: z.object({ q: z.string() }) });\n"
                "export const parseResume = tool(async ({ id }) => id, { name: 'parse_resume', schema: z.object({ id: z.string() }) });\n"
                "export const scoreCandidate = tool(async ({ id }) => id, { name: 'score_candidate', schema: z.object({ id: z.string() }) });\n"
                "export const checkAvailability = tool(async ({ id }) => id, { name: 'check_availability', schema: z.object({ id: z.string() }) });\n"
                "export const scheduleScreen = tool(async ({ id }) => id, { name: 'schedule_screen', schema: z.object({ id: z.string() }) });\n"
                "export const recordDecision = tool(async ({ id }) => id, { name: 'record_decision', schema: z.object({ id: z.string() }) });\n"
                "export const ALL_TOOLS = [\n"
                "  searchJobs, parseResume, scoreCandidate, checkAvailability, scheduleScreen, recordDecision,\n"
                "];\n"
            ),
            "src/tools.test.ts": (
                "import { tool } from '@langchain/core/tools';\n"
                "export const dummyTestTool = tool(async () => 'x', { name: 'test_only_tool' });\n"
            ),
            "dist/main.js": "// compiled bundle\nexport {};\n",
        },
    )
    output = tmp_path / "out"

    assert _read_mode("archive", source, output) == 0

    document = _agents(output)
    assert wire_problems(document) == []
    assert ai.calls == []
    assert document["status"] == "found"
    assert document["truncated"] is False
    assert len(document["agents"]) == 1

    agent = document["agents"][0]
    assert agent["entry"] == "src/main.ts"
    assert agent["subfolder"] == ""
    assert agent["framework"] == {"name": "langgraph", "version": None, "label": None}
    assert agent["confidence"] == "high"
    assert agent["estimates"]["tools"] == 6
    assert {"AGENTCC_MODEL", "AGENTCC_API_KEY", "AGENTCC_BASE_URL"} <= set(agent["env_names"])
    assert "OPENAI_API_KEY" not in agent["env_names"]
    assert "UNUSED_DOC_ONLY" not in agent["env_names"]
    assert "HARNESS_OBSERVABILITY_API_KEY" not in agent["env_names"]
    assert "FI_API_KEY" not in agent["env_names"]
    assert "NODE_OPTIONS" not in agent["env_names"]
    assert agent["required_env_names"] == ["AGENTCC_API_KEY"]
    assert agent["instrumentation"] == "traceai"


def test_mixed_repo_scan_isolates_frameworks_env_tools_and_truncation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ai: FakeAi
) -> None:
    monkeypatch.setattr(agent_scan, "FolderChecker", scan_folders.FolderChecker)

    # 1. Mixed GitHub repo: CrewAI Python at root + LangGraph JS in web/ + >1 MiB JS file.
    mixed = _write(
        tmp_path / "mixed",
        {
            "pyproject.toml": "[project]\nname = 'mixed'\n",
            "web/package.json": json.dumps({"name": "web"}),
            "graph.py": (
                "from crewai import Crew\n"
                "import os\n"
                "from langchain_core.tools import tool\n"
                "Crew()\n"
                "@tool\n"
                "def py_tool():\n"
                "    return os.environ['DB_URL']\n"
            ),
            "web/src/agent.ts": (
                "import { StateGraph } from '@langchain/langgraph';\n"
                "import { tool } from '@langchain/core/tools';\n"
                "if (!process.env.AGENTCC_API_KEY) throw new Error('missing');\n"
                "export const t1 = tool(async () => '1', { name: 'js_one' });\n"
                "export const t2 = tool(async () => '2', { name: 'js_two' });\n"
                "export const g = new StateGraph<any>(s);\n"
            ),
            "web/big.js": "export const x = 1;\n" * 60_000,
        },
    )
    out_mixed = tmp_path / "out-mixed"
    assert _read_mode("github", mixed, out_mixed) == 0
    doc_mixed = _agents(out_mixed)
    assert wire_problems(doc_mixed) == []
    by_entry = {row["entry"]: row for row in doc_mixed["agents"]}
    assert by_entry["graph.py"]["framework"] == {
        "name": "crewai",
        "version": None,
        "label": None,
    }
    assert by_entry["graph.py"]["confidence"] == "high"
    assert by_entry["graph.py"]["env_names"] == ["DB_URL"]
    assert by_entry["graph.py"]["required_env_names"] == ["DB_URL"]
    assert by_entry["graph.py"]["estimates"]["tools"] == 1

    assert by_entry["web/src/agent.ts"]["framework"] == {
        "name": "langgraph",
        "version": None,
        "label": None,
    }
    assert by_entry["web/src/agent.ts"]["confidence"] == "high"
    assert by_entry["web/src/agent.ts"]["env_names"] == ["AGENTCC_API_KEY"]
    assert by_entry["web/src/agent.ts"]["estimates"]["tools"] == 2
    assert doc_mixed["truncated"] is True

    # 2. Python-only listed repo beside >1 MiB JS, symlinked JS, and capped JS imports is NOT truncated.
    py_only = _write(
        tmp_path / "py_only",
        {
            "graph.py": "from crewai import Crew\nCrew()\n",
            "web/big.js": "export const x = 1;\n" * 60_000,
            **{
                f"web/m{i:02}.ts": f"import {{ v{(i + 1) % 6} }} from './m{(i + 1) % 6:02}.js';\nexport const v{i} = v{(i + 1) % 6};\n"
                for i in range(6)
            },
        },
    )
    os.symlink("/nonexistent/target.ts", py_only / "web" / "link.ts")
    with monkeypatch.context() as mp:
        mp.setattr(scan_walk, "_MAX_JS_JOINED", 3)
        out_py = tmp_path / "out-py"
        assert _read_mode("github", py_only, out_py) == 0
    doc_py = _agents(out_py)
    assert wire_problems(doc_py) == []
    assert _entries(doc_py) == ["graph.py"]
    assert doc_py["agents"][0]["framework"]["name"] == "crewai"
    assert doc_py["truncated"] is False

    # 3. JS-listed repo hitting _MAX_JS_JOINED truthfully sets truncated=True.
    js_capped = _write(
        tmp_path / "js_capped",
        {
            "src/main.ts": (
                "import { StateGraph } from '@langchain/langgraph';\n"
                "export const g = new StateGraph<any>(s);\n"
            ),
            **{
                f"src/m{i:02}.ts": f"import {{ v{(i + 1) % 6} }} from './m{(i + 1) % 6:02}.js';\nexport const v{i} = v{(i + 1) % 6};\n"
                for i in range(6)
            },
        },
    )
    with monkeypatch.context() as mp:
        mp.setattr(scan_walk, "_MAX_JS_JOINED", 3)
        out_js_cap = tmp_path / "out-js-cap"
        assert _read_mode("github", js_capped, out_js_cap) == 0
    doc_js_cap = _agents(out_js_cap)
    assert wire_problems(doc_js_cap) == []
    assert _entries(doc_js_cap) == ["src/main.ts"]
    assert doc_js_cap["truncated"] is True

    # 4. Mixed upload prefers root agent.py over small frontend web/src/lib/suggest.ts.
    mixed_upload = _write(
        tmp_path / "mixed_upload",
        {
            "agent.py": CLIENT,
            "web/package.json": json.dumps({"name": "web"}),
            "web/src/lib/suggest.ts": (
                "import { ChatOpenAI } from '@langchain/openai';\n"
                "export const llm = new ChatOpenAI({}).bindTools([suggest]);\n"
            ),
        },
    )
    out_upload = tmp_path / "out-upload"
    assert _read_mode("archive", mixed_upload, out_upload) == 0
    doc_upload = _agents(out_upload)
    assert wire_problems(doc_upload) == []
    assert _entries(doc_upload) == ["agent.py"]
    assert doc_upload["truncated"] is True

    # 5. CrewAI Python + plain AI-found JS agent in same root: JS row gets unknown, never crewai.
    ai_mixed = _write(
        tmp_path / "ai_mixed",
        {
            "crew.py": "from crewai import Crew\nCrew()\n",
            "web/agent.ts": SCRIPT_AGENT,
        },
    )
    ai.outcome = _outcome("pairs", [("", "web/agent.ts")])
    with monkeypatch.context() as mp:
        mp.setattr(
            agent_scan,
            "walk_repo",
            lambda *args, **kwargs: _walk(
                source_outside_side=True, script_outside_side=True
            ),
        )
        out_ai = tmp_path / "out-ai"
        assert _read_mode("github", ai_mixed, out_ai) == 0
    doc_ai = _agents(out_ai)
    assert wire_problems(doc_ai) == []
    ai_by_entry = {row["entry"]: row for row in doc_ai["agents"]}
    assert ai_by_entry["web/agent.ts"]["framework"] == {
        "name": "unknown",
        "version": None,
        "label": None,
    }


SERVER_TS = (
    "import express from 'express';\n"
    "const app = express();\n"
    "app.get('/health', (_req, res) => res.send('ok'));\n"
    "app.post('/v1/chat/completions', (_req, res) => res.json({}));\n"
    "app.listen(process.env.PORT);\n"
)
BATCH_TS = (
    "import { readdirSync, writeFileSync } from 'node:fs';\n"
    "for (const name of readdirSync('data')) writeFileSync(`out/${name}`, name);\n"
    "process.exit(0);\n"
)
CLIENT_TS = "import Anthropic from '@anthropic-ai/sdk';\nexport const client = new Anthropic();\n"
START_SCRIPT = json.dumps(
    {
        "type": "module",
        "scripts": {"start": "node src/server.ts", "batch": "node src/main.ts"},
        "dependencies": {"@anthropic-ai/sdk": "^0.40.0", "express": "^4.19.0"},
    }
)
SERVER_CMD = 'FROM node:22-slim\nWORKDIR /app\nCOPY . .\nCMD ["node","src/server.ts"]\n'
SERVER_AND_BATCH = {
    "src/agent.ts": CLIENT_TS,
    "src/main.ts": BATCH_TS,
    "src/server.ts": SERVER_TS,
}


@pytest.mark.parametrize(
    "start",
    [{"Dockerfile": SERVER_CMD}, {"package.json": START_SCRIPT}],
    ids=["dockerfile-cmd", "start-script"],
)
def test_an_uploads_start_command_decides_its_entry_over_the_models_pick(
    tmp_path, ai, start
) -> None:
    source = _write(tmp_path / "source", {**SERVER_AND_BATCH, **start})
    ai.outcome = _outcome("pairs", [("", "src/main.ts")])

    assert _scan(_job("archive"), source, tmp_path / "out") == 0

    [agent] = _agents(tmp_path / "out")["agents"]
    assert agent["entry"] == "src/server.ts"
    assert agent["entry_options"] == [
        {"path": "src/server.ts", "reason": "start_command"},
        {"path": "src/main.ts", "reason": "picked"},
        {"path": "src/agent.ts", "reason": "runnable"},
    ]


@pytest.mark.parametrize(
    "dockerfile",
    [
        "FROM node:22\nCMD node src/server.ts | tee run.log\n",
        'FROM node:22\nCMD ["node", \n',
        'FROM node:22\nCMD ["node", "dist/server.js"]\n',
    ],
    ids=["shell-pipe", "broken-json", "missing-file"],
)
def test_a_dockerfile_the_scan_cannot_use_keeps_the_models_pick(
    tmp_path, ai, dockerfile
) -> None:
    source = _write(tmp_path / "source", {**SERVER_AND_BATCH, "Dockerfile": dockerfile})
    ai.outcome = _outcome("pairs", [("", "src/main.ts")])

    assert _scan(_job("archive"), source, tmp_path / "out") == 0

    [agent] = _agents(tmp_path / "out")["agents"]
    assert agent["entry"] == "src/main.ts"
    assert agent["entry_options"][:2] == [
        {"path": "src/main.ts", "reason": "picked"},
        {"path": "src/server.ts", "reason": "serves"},
    ]


def test_agents_sharing_a_folder_keep_their_own_entries(tmp_path, ai) -> None:
    source = _write(tmp_path / "source", {**SERVER_AND_BATCH, "Dockerfile": SERVER_CMD})
    ai.outcome = _outcome("pairs", [("", "src/main.ts"), ("", "src/agent.ts")])

    assert _scan(_job(), source, tmp_path / "out") == 0

    document = _agents(tmp_path / "out")
    assert sorted(_entries(document)) == ["src/agent.ts", "src/main.ts"]
    for agent in document["agents"]:
        options = agent["entry_options"]
        assert options[0] == {"path": agent["entry"], "reason": "picked"}
        assert {"path": "src/server.ts", "reason": "start_command"} in options


def test_a_walk_rows_entry_follows_its_folders_dockerfile(tmp_path, ai) -> None:
    source = _write(
        tmp_path / "source",
        {
            "graph.py": GRAPH,
            "app.py": "import graph\n",
            "Dockerfile": 'FROM python:3.12\nCMD ["python", "app.py"]\n',
        },
    )

    assert _scan(_job("archive"), source, tmp_path / "out") == 0

    [agent] = _agents(tmp_path / "out")["agents"]
    assert ai.calls == []
    assert agent["entry"] == "app.py"
    assert agent["entry_options"] == [
        {"path": "app.py", "reason": "start_command"},
        {"path": "graph.py", "reason": "picked"},
    ]


def test_a_python_package_uploads_module_start_command_over_graph(tmp_path, ai) -> None:
    source = _write(
        tmp_path / "source",
        {
            "agent/__init__.py": "",
            "agent/graph.py": "from .tools import t\n" + GRAPH,
            "agent/tools.py": "t = 1\n",
            "agent/server.py": "from .graph import build\nprint('serve')\n",
            "Dockerfile": 'FROM python:3.12\nCMD ["python", "-m", "agent.server"]\n',
        },
    )

    assert _scan(_job("archive"), source, tmp_path / "out") == 0

    [agent] = _agents(tmp_path / "out")["agents"]
    assert ai.calls == []
    assert agent["entry"] == "agent/server.py"
    assert agent["entry_options"][:2] == [
        {"path": "agent/server.py", "reason": "start_command"},
        {"path": "agent/graph.py", "reason": "picked"},
    ]


def test_scan_enriches_multifile_langgraph_nine_tools_and_wire_fields(
    tmp_path, ai
) -> None:
    tool_defs = "\n\n".join(
        f"@tool\ndef hr_tool_{i}(emp_id: str) -> str:\n"
        f'    """HR payroll tool {i}."""\n'
        f'    return f"{i}:{{emp_id}}"\n'
        for i in range(1, 10)
    )
    source = _write(
        tmp_path / "source",
        {
            "requirements.txt": "langgraph==0.2.55\nlangchain-openai>=0.2.0\n",
            "tools.py": "from langchain_core.tools import tool\n\n" + tool_defs,
            "agent.py": (
                "from langchain_openai import ChatOpenAI\n"
                "from langgraph.graph import StateGraph\n"
                "from langgraph.prebuilt import ToolNode\n"
                "from tools import (\n"
                "    hr_tool_1, hr_tool_2, hr_tool_3,\n"
                "    hr_tool_4, hr_tool_5, hr_tool_6,\n"
                "    hr_tool_7, hr_tool_8, hr_tool_9,\n"
                ")\n"
                'SYSTEM_PROMPT = "You are an HR payroll assistant helping employees with benefits."\n'
                "TOOLS = [\n"
                "    hr_tool_1, hr_tool_2, hr_tool_3,\n"
                "    hr_tool_4, hr_tool_5, hr_tool_6,\n"
                "    hr_tool_7, hr_tool_8, hr_tool_9,\n"
                "]\n"
                "builder = StateGraph(dict)\n"
                'builder.add_node("tools", ToolNode(TOOLS))\n'
                "llm = ChatOpenAI().bind_tools(TOOLS)\n"
                "graph = builder.compile()\n"
            ),
        },
    )

    assert _scan(_job(), source, tmp_path / "out") == 0

    [agent] = _agents(tmp_path / "out")["agents"]
    assert ai.calls == []
    assert agent["estimates"]["tools"] == 9
    assert sorted(agent["tool_names"]) == [f"hr_tool_{i}" for i in range(1, 10)]
    assert len(agent["tools"]) == 9
    assert agent["prompt"]["has_prompt"] is True
    assert isinstance(agent["run_mode"], dict)
    assert agent["install_command"]
    assert agent["start_command"]
    assert agent["framework_version"] == "0.2.55"
    assert isinstance(agent["secondary_frameworks"], list)


def test_scan_counts_handoff_tools_alongside_decorated_tools(tmp_path, ai) -> None:
    tool_defs = "\n\n".join(
        f"@tool\ndef support_tool_{i}(ticket_id: str) -> str:\n"
        f'    """Support tool {i}."""\n'
        f"    return ticket_id\n"
        for i in range(1, 6)
    )
    source = _write(
        tmp_path / "source",
        {
            "tools.py": "from langchain_core.tools import tool\n\n" + tool_defs,
            "agent.py": (
                "from langchain_openai import ChatOpenAI\n"
                "from langgraph.graph import StateGraph\n"
                "from langgraph.prebuilt import create_react_agent\n"
                "from langgraph_supervisor import create_supervisor\n"
                "from langgraph_swarm import create_handoff_tool\n"
                "from tools import (\n"
                "    support_tool_1, support_tool_2, support_tool_3,\n"
                "    support_tool_4, support_tool_5,\n"
                ")\n"
                "def transfer_to_billing(reason: str) -> str:\n"
                "    return reason\n"
                'to_shipping = create_handoff_tool(agent_name="shipping")\n'
                "llm = ChatOpenAI()\n"
                'returns_agent = create_react_agent(llm, [support_tool_1], name="returns")\n'
                "supervisor = create_supervisor(agents=[returns_agent], model=llm)\n"
                "builder = StateGraph(dict)\n"
            ),
        },
    )

    assert _scan(_job(), source, tmp_path / "out") == 0

    [agent] = _agents(tmp_path / "out")["agents"]
    assert agent["estimates"]["tools"] == 8
    assert {
        "support_tool_1",
        "support_tool_2",
        "support_tool_3",
        "support_tool_4",
        "support_tool_5",
        "transfer_to_billing",
        "transfer_to_shipping",
        "transfer_to_returns",
    } == set(agent["tool_names"])


def test_scan_counts_langchain_js_tools(tmp_path, ai) -> None:
    source = _write(
        tmp_path / "source",
        {
            "package.json": json.dumps(
                {
                    "name": "js-support-agent",
                    "type": "module",
                    "dependencies": {
                        "@langchain/core": "^0.3.0",
                        "@langchain/langgraph": "^0.2.0",
                    },
                }
            ),
            "src/agent.ts": (
                "import { tool } from '@langchain/core/tools';\n"
                "import { createReactAgent } from '@langchain/langgraph/prebuilt';\n\n"
                "const getOrder = tool(async ({ id }) => id, {\n"
                '  name: "get_order",\n'
                '  description: "Fetch order details",\n'
                "});\n"
                "const cancelOrder = tool(async ({ id }) => id, {\n"
                '  name: "cancel_order",\n'
                '  description: "Cancel an order",\n'
                "});\n"
                "const refundOrder = tool(async ({ id }) => id, {\n"
                '  name: "refund_order",\n'
                '  description: "Refund an order",\n'
                "});\n"
                "export const agent = createReactAgent({\n"
                "  llm,\n"
                "  tools: [getOrder, cancelOrder, refundOrder],\n"
                "});\n"
            ),
        },
    )

    assert _scan(_job(), source, tmp_path / "out") == 0

    [agent] = _agents(tmp_path / "out")["agents"]
    assert ai.calls == []
    assert agent["estimates"]["tools"] == 3
    assert set(agent["tool_names"]) == {"get_order", "cancel_order", "refund_order"}


def test_scan_includes_try_except_environ_subscript_in_required_env_names(
    tmp_path, ai
) -> None:
    source = _write(
        tmp_path / "source",
        {
            "db.py": (
                "import os\n\n"
                "def open_db(host):\n"
                "    return host\n\n"
                "def connect():\n"
                "    try:\n"
                '        return open_db(host=os.environ["DB_HOST"])\n'
                "    except Exception:\n"
                "        return None\n"
            ),
            "agent.py": (
                "from langgraph.graph import StateGraph\n"
                "from db import connect\n\n"
                "connect()\n"
                "graph = StateGraph(dict)\n"
            ),
        },
    )

    assert _scan(_job(), source, tmp_path / "out") == 0

    [agent] = _agents(tmp_path / "out")["agents"]
    assert "DB_HOST" in agent["required_env_names"]
    assert "DB_HOST" in agent["env_names"]


def test_scan_monorepo_subfolders_do_not_cross_contaminate_tools_or_envs(
    tmp_path, ai
) -> None:
    source = _write(
        tmp_path / "source",
        {
            "agents/hr/tools.py": (
                "from langchain_core.tools import tool\n"
                "@tool\n"
                "def hr_payroll_tool(x: str) -> str:\n"
                "    return x\n"
            ),
            "agents/hr/agent.py": (
                "import os\n"
                "from langgraph.graph import StateGraph\n"
                "from tools import hr_payroll_tool\n"
                'HR_TOKEN = os.environ["HR_API_TOKEN"]\n'
                "graph = StateGraph(dict)\n"
            ),
            "agents/support/tools.py": (
                "from langchain_core.tools import tool\n"
                "@tool\n"
                "def support_ticket_tool(x: str) -> str:\n"
                "    return x\n"
            ),
            "agents/support/agent.py": (
                "import os\n"
                "from langgraph.graph import StateGraph\n"
                "from tools import support_ticket_tool\n"
                'SUPPORT_TOKEN = os.environ["SUPPORT_API_TOKEN"]\n'
                "graph = StateGraph(dict)\n"
            ),
        },
    )

    assert _scan(_job(), source, tmp_path / "out") == 0

    agents = {a["subfolder"]: a for a in _agents(tmp_path / "out")["agents"]}
    assert agents["agents/hr"]["estimates"]["tools"] == 1
    assert agents["agents/hr"]["tool_names"] == ["hr_payroll_tool"]
    assert "HR_API_TOKEN" in agents["agents/hr"]["required_env_names"]
    assert "SUPPORT_API_TOKEN" not in agents["agents/hr"]["required_env_names"]
    assert agents["agents/support"]["estimates"]["tools"] == 1
    assert agents["agents/support"]["tool_names"] == ["support_ticket_tool"]
    assert "SUPPORT_API_TOKEN" in agents["agents/support"]["required_env_names"]
    assert "HR_API_TOKEN" not in agents["agents/support"]["required_env_names"]


def test_scan_enrichment_fault_emits_tools_counted_false_without_crashing(
    tmp_path, monkeypatch, caplog
) -> None:
    import fi.alk.harness.static_tools_prompts as stp

    def boom(*args, **kwargs):
        raise ZeroDivisionError("unexpected extractor crash")

    monkeypatch.setattr(stp, "extract_tools_and_prompts", boom)
    source = _write(tmp_path / "source", {"agent.py": GRAPH})

    with caplog.at_level(logging.WARNING, logger=agent_scan.logger.name):
        assert _scan(_job(), source, tmp_path / "out") == 0

    [agent] = _agents(tmp_path / "out")["agents"]
    assert agent["estimates"]["tools"] == 0
    assert agent["estimates"]["tools_counted"] is False
    assert "tools" not in agent
    assert "tool_names" not in agent
    assert any(
        "static tool extraction skipped" in r.getMessage() for r in caplog.records
    )


def test_scan_secondary_frameworks_do_not_duplicate_primary_and_env_runs_before_ai(
    tmp_path, checker, env_ai, monkeypatch
) -> None:
    import fi.alk.harness.static_env_runtime as ser

    calls: list[str] = []
    orig_analyze = ser.analyze_env_and_runtime

    def spy_analyze(*args, **kwargs):
        calls.append("static_env")
        return orig_analyze(*args, **kwargs)

    async def spy_env_ai(source, rows, *, seconds, on_turn_end):
        calls.append("llm_env_ai")
        return EnvAiOutcome({}, complete=True)

    monkeypatch.setattr(ser, "analyze_env_and_runtime", spy_analyze)
    monkeypatch.setattr(agent_scan, "classify_required_envs", spy_env_ai)

    source = _write(
        tmp_path / "source",
        {
            "agent.py": (
                "import os\n"
                "from langgraph.graph import StateGraph\n"
                "from langchain_openai import ChatOpenAI\n"
                'API_KEY = os.environ["OPENAI_API_KEY"]\n'
                'MAYBE = os.getenv("MAYBE_KEY")\n'
                "graph = StateGraph(dict)\n"
                "llm = ChatOpenAI()\n"
            ),
        },
    )
    checker.name = "langgraph"

    assert _scan(_job(), source, tmp_path / "out") == 0

    assert calls[:2] == ["static_env", "llm_env_ai"]
    [agent] = _agents(tmp_path / "out")["agents"]
    assert "langgraph" not in agent["secondary_frameworks"]


def test_scan_secondary_frameworks_dedupes_canonical_primary_and_respects_walk_optional(
    tmp_path, monkeypatch
) -> None:
    import fi.alk.harness.static_env_runtime as ser

    def fake_env_runtime(*args, **kwargs):
        return {
            "env_vars": {
                "required": ["OPT_MODEL", "EXTRA_REQ"],
                "optional": [],
                "unclear": [],
                "either_or_groups": [],
            },
            "run_mode": {"mode": "cli", "language": "python", "confidence": "high"},
        }

    monkeypatch.setattr(ser, "analyze_env_and_runtime", fake_env_runtime)
    source = _write(tmp_path / "source", {"agent.py": GRAPH})
    candidate = Candidate(
        entry="agent.py",
        subfolder="",
        sign="framework",
        side=False,
        builds=("llama_index", "langchain"),
        build_may_stop="",
        partial=False,
        env_names=("OPT_MODEL",),
        tools=0,
        prompt_files=0,
        evidence=(),
        env_reads=(("OPT_MODEL", "optional", "agent.py", 4),),
    )
    row = Row(
        candidate=candidate,
        framework={"name": "other", "version": None, "label": "llama_index"},
        finished=True,
        found_by_ai=False,
    )
    scan = agent_scan._Scan(upload=False, source=source, deadline=math.inf)

    [enriched] = agent_scan._enrich_rows_static(
        scan,
        [row],
        orig_subfolders={"agent.py": ""},
        all_subfolders=frozenset(),
        clock=lambda: 0.0,
    )

    assert enriched.secondary_frameworks == ("langchain",)
    assert "OPT_MODEL" not in enriched.candidate.required_env
    assert "EXTRA_REQ" in enriched.candidate.required_env

    expired_scan = agent_scan._Scan(upload=False, source=source, deadline=0.5)
    [expired] = agent_scan._enrich_rows_static(
        expired_scan,
        [row],
        orig_subfolders={"agent.py": ""},
        all_subfolders=frozenset(),
        clock=lambda: 0.0,
    )
    assert expired.tools_counted is False
    assert expired.tools is None
    assert expired.tool_names is None


def test_scan_sentry_dsn_stays_optional_and_budget_expiry_uncounted(
    tmp_path, ai, monkeypatch
) -> None:
    import fi.alk.harness.static_tools_prompts as stp

    source = _write(
        tmp_path / "source",
        {
            "agent.py": (
                GRAPH
                + "import os\n"
                + "import sentry_sdk\n"
                + 'sentry_sdk.init(dsn=os.getenv("SENTRY_DSN"))\n'
                + 'KEY = os.environ["OPENAI_API_KEY"]\n'
            ),
        },
    )

    orig_extract = stp.extract_tools_and_prompts

    def expired_extract(*args, **kwargs):
        kwargs["budget_seconds"] = 0.0
        return orig_extract(*args, **kwargs)

    monkeypatch.setattr(stp, "extract_tools_and_prompts", expired_extract)

    assert _scan(_job(), source, tmp_path / "out") == 0

    [agent] = _agents(tmp_path / "out")["agents"]
    assert "OPENAI_API_KEY" in agent["required_env_names"]
    assert "SENTRY_DSN" not in agent["required_env_names"]
    assert agent["estimates"]["tools_counted"] is False
    assert "tools" not in agent
    assert "tool_names" not in agent


def test_scan_preserves_google_application_credentials_in_env_names(
    tmp_path, ai
) -> None:
    source = _write(
        tmp_path / "source",
        {
            "agent.py": (
                "import os\n"
                "from google import genai\n"
                "from langgraph.graph import StateGraph\n"
                'creds = os.getenv("GOOGLE_APPLICATION_CREDENTIALS")\n'
                "client = genai.Client(vertexai=True, project='p')\n"
                "graph = StateGraph(dict)\n"
            ),
        },
    )

    assert _scan(_job(), source, tmp_path / "out") == 0

    [agent] = _agents(tmp_path / "out")["agents"]
    assert "GOOGLE_APPLICATION_CREDENTIALS" in agent["env_names"]
    assert "GOOGLE_API_KEY" not in agent["required_env_names"]


def test_unified_ts_langgraph_emits_entry_options_instrumentation_zod_layer2_and_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ai: FakeAi
) -> None:
    monkeypatch.setattr(agent_scan, "FolderChecker", scan_folders.FolderChecker)
    source = _write(
        tmp_path / "unified-langgraph",
        {
            "package.json": json.dumps(
                {
                    "name": "unified-langgraph",
                    "type": "module",
                    "main": "dist/main.js",
                    "scripts": {"start": "node src/main.ts"},
                    "dependencies": {
                        "@langchain/core": "^0.3.42",
                        "@langchain/langgraph": "^0.2.57",
                        "@langchain/openai": "^0.5.0",
                        "@traceai/fi-core": "^1.4.1",
                        "@traceai/langchain": "^1.4.1",
                        "zod": "^3.24.2",
                    },
                }
            ),
            "Dockerfile": 'FROM node:22-slim\nCMD ["npm", "start"]\n',
            "src/main.ts": (
                "import { loadConfig } from './config.js';\n"
                "import { initTracing } from './tracing.js';\n"
                "import { buildGraph } from './graph.js';\n"
                "export async function start() {\n"
                "  const config = loadConfig(process.env);\n"
                "  await initTracing();\n"
                "  return buildGraph(config);\n"
                "}\n"
            ),
            "src/config.ts": (
                "import { z } from 'zod';\n"
                "const envSchema = z.object({\n"
                "  ZOD_DATABASE_URL: z.string().min(1),\n"
                "  ZOD_LOG_LEVEL: z.string().optional(),\n"
                "});\n"
                "export const parsedEnv = envSchema.parse(process.env);\n"
                "export function loadConfig(env: Record<string, string | undefined>) {\n"
                "  const model = env.AGENTCC_MODEL?.trim() || 'gpt-4o-mini';\n"
                "  const apiKey = env.AGENTCC_API_KEY?.trim();\n"
                "  if (!apiKey) {\n"
                "    throw new Error('AGENTCC_API_KEY is required');\n"
                "  }\n"
                "  return { model, apiKey, db: parsedEnv.ZOD_DATABASE_URL };\n"
                "}\n"
            ),
            "src/tracing.ts": (
                "export async function initTracing() {\n"
                "  const { register } = await import('@traceai/fi-core');\n"
                "  const { LangChainInstrumentation } = await import('@traceai/langchain');\n"
                "  const provider = register({ projectName: 'unified-langgraph' });\n"
                "  new LangChainInstrumentation().manuallyInstrument({ provider });\n"
                "}\n"
            ),
            "src/graph.ts": (
                "import { StateGraph, Annotation } from '@langchain/langgraph';\n"
                "import { ChatOpenAI } from '@langchain/openai';\n"
                "import { tool } from '@langchain/core/tools';\n"
                "const t1 = tool(async () => '1', { name: 'lookup_user' });\n"
                "const t2 = tool(async () => '2', { name: 'fetch_orders' });\n"
                "const t3 = tool(async () => '3', { name: 'issue_refund' });\n"
                "const State = Annotation.Root({ messages: Annotation<any[]>() });\n"
                "export function buildGraph(cfg: { model: string; apiKey: string }) {\n"
                "  const llm = new ChatOpenAI({ model: cfg.model, apiKey: cfg.apiKey }).bindTools([t1, t2, t3]);\n"
                "  return new StateGraph<typeof State.State>(State)\n"
                "    .addNode('agent', async () => llm.invoke([]))\n"
                "    .compile();\n"
                "}\n"
            ),
        },
    )
    output = tmp_path / "out"

    assert _read_mode("archive", source, output) == 0

    document = _agents(output)
    assert wire_problems(document) == []
    assert ai.calls == []
    assert document["status"] == "found"
    assert document["truncated"] is False
    [agent] = document["agents"]
    assert agent["entry"] == "src/main.ts"
    assert agent["framework"] == {"name": "langgraph", "version": None, "label": None}
    assert agent["instrumentation"] == "traceai"
    assert agent["estimates"]["tools"] == 3
    assert {"AGENTCC_API_KEY", "AGENTCC_MODEL", "ZOD_DATABASE_URL", "ZOD_LOG_LEVEL"} <= set(
        agent["env_names"]
    )
    assert set(agent["required_env_names"]) == {"AGENTCC_API_KEY", "ZOD_DATABASE_URL"}
    assert "OPENAI_API_KEY" not in agent["env_names"]
    assert agent["entry_options"][0] == {"path": "src/main.ts", "reason": "start_command"}


def test_unified_mixed_repo_isolates_python_vercel_mastra_and_supervisor_agents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ai: FakeAi
) -> None:
    monkeypatch.setattr(agent_scan, "FolderChecker", scan_folders.FolderChecker)
    source = _write(
        tmp_path / "polyglot-agents",
        {
            "py_agent/pyproject.toml": "[project]\nname = 'py-agent'\n",
            "py_agent/agent.py": (
                "from crewai import Crew\n"
                "import os\n"
                "from langchain_core.tools import tool\n"
                "Crew()\n"
                "@tool\n"
                "def py_lookup():\n"
                "    return os.environ['PY_SECRET']\n"
            ),
            "vercel_app/package.json": json.dumps(
                {
                    "name": "vercel-app",
                    "scripts": {"start": "node src/agent.ts"},
                    "dependencies": {"ai": "^4.0.0", "@ai-sdk/openai": "^1.0.0"},
                }
            ),
            "vercel_app/src/agent.ts": (
                "import { ToolLoopAgent } from 'ai';\n"
                "import { openai } from '@ai-sdk/openai';\n"
                "if (!process.env.VERCEL_TOKEN) throw new Error('missing');\n"
                "export const agent = new ToolLoopAgent({ model: openai('gpt-4o') });\n"
            ),
            "mastra_app/package.json": json.dumps(
                {
                    "name": "mastra-app",
                    "dependencies": {
                        "@mastra/core": "^0.10.0",
                        "@opentelemetry/sdk-node": "^0.52.0",
                        "@opentelemetry/exporter-trace-otlp-http": "^0.52.0",
                    },
                }
            ),
            "mastra_app/src/agent.ts": (
                "import { Agent } from '@mastra/core/agent';\n"
                "import { NodeSDK } from '@opentelemetry/sdk-node';\n"
                "import { OTLPTraceExporter } from '@opentelemetry/exporter-trace-otlp-http';\n"
                "new NodeSDK({ traceExporter: new OTLPTraceExporter() }).start();\n"
                "if (!process.env.MASTRA_KEY) throw new Error('missing');\n"
                "export const bot = new Agent({ name: 'support' });\n"
            ),
            "supervisor_app/package.json": json.dumps(
                {
                    "name": "supervisor-app",
                    "dependencies": {
                        "@langchain/langgraph-supervisor": "^0.0.15",
                        "@traceai/fi-core": "^1.4.1",
                    },
                }
            ),
            "supervisor_app/src/agent.ts": (
                "import { createSupervisor } from '@langchain/langgraph-supervisor';\n"
                "import { register } from '@traceai/fi-core';\n"
                "register({ projectName: 'sup' });\n"
                "if (!process.env.SUPERVISOR_KEY) throw new Error('missing');\n"
                "export const app = createSupervisor({ agents: [], llm });\n"
            ),
        },
    )
    output = tmp_path / "out"

    assert _read_mode("github", source, output) == 0

    document = _agents(output)
    assert wire_problems(document) == []
    assert ai.calls == []
    assert document["truncated"] is False
    by_entry = {row["entry"]: row for row in document["agents"]}
    assert set(by_entry) == {
        "py_agent/agent.py",
        "vercel_app/src/agent.ts",
        "mastra_app/src/agent.ts",
        "supervisor_app/src/agent.ts",
    }

    py_row = by_entry["py_agent/agent.py"]
    assert py_row["framework"] == {"name": "crewai", "version": None, "label": None}
    assert py_row["env_names"] == ["PY_SECRET"]
    assert py_row["estimates"]["tools"] == 1
    assert "instrumentation" not in py_row

    vercel_row = by_entry["vercel_app/src/agent.ts"]
    assert vercel_row["framework"] == {"name": "other", "version": None, "label": "vercel_ai"}
    assert set(vercel_row["env_names"]) == {"OPENAI_API_KEY", "VERCEL_TOKEN"}
    assert vercel_row["entry_options"][0] == {
        "path": "vercel_app/src/agent.ts",
        "reason": "start_command",
    }

    mastra_row = by_entry["mastra_app/src/agent.ts"]
    assert mastra_row["framework"] == {"name": "other", "version": None, "label": "mastra"}
    assert mastra_row["env_names"] == ["MASTRA_KEY"]
    assert mastra_row["instrumentation"] == "opentelemetry"

    sup_row = by_entry["supervisor_app/src/agent.ts"]
    assert sup_row["framework"] == {"name": "langgraph", "version": None, "label": None}
    assert sup_row["env_names"] == ["SUPERVISOR_KEY"]
    assert sup_row["instrumentation"] == "traceai"


@pytest.mark.parametrize(
    ("retryable", "error_kind", "expected_substring", "forbidden_substring"),
    [
        (
            False,
            "auth",
            "We couldn't reach or sign in to the model provider.",
            "refused",
        ),
        (False, "quota", "quota or billing limit", "refused"),
        (False, "bad_request", "invalid", "refused"),
        (False, "policy_refusal", "The model refused the request", "sign in"),
        (False, "unknown", "model configuration is checked", "refused"),
        (True, "quota", "rate-limited or exhausted quota", "refused"),
        (True, "unknown", "a retry may get through", "refused"),
    ],
)
def test_model_error_failure_message_matches_error_kind(
    tmp_path, ai, retryable, error_kind, expected_substring, forbidden_substring
) -> None:
    source = _write(tmp_path / "source", {"app/main.py": PLAIN})
    ai.outcome = AiOutcome(
        "model_error",
        (),
        0,
        True,
        retryable,
        "fixed words",
        error_kind=error_kind,
    )
    output = tmp_path / "out"

    assert _scan(_job(), source, output) == (1 if retryable else 78)

    failure = _read(output, "failure.json")
    assert failure["code"] == "scan_model_error"
    assert failure["retryable"] is retryable
    assert expected_substring in failure["message"]
    assert forbidden_substring not in failure["message"].lower()


def test_free_code_walk_discovers_node_http_agent_from_package_json_without_model_step(
    tmp_path, ai
) -> None:
    """A Node subfolder with package.json start script, non-builder runtime import, and HTTP listen is found for free."""
    source = _write(
        tmp_path / "source",
        {
            "agents/social-post/package.json": json.dumps(
                {
                    "name": "social-post-agent",
                    "private": True,
                    "scripts": {"start": "node server.mjs"},
                    "dependencies": {
                        "@future-agi/omega-runtime": "file:./omega-runtime.tgz",
                    },
                }
            ),
            "agents/social-post/server.mjs": (
                "import http from 'node:http';\n"
                "import { createRuntime } from '@future-agi/omega-runtime';\n"
                "const runtime = createRuntime({ name: 'social' });\n"
                "const server = http.createServer((_req, res) => res.end(String(runtime)));\n"
                "server.listen(process.env.PORT || 3000);\n"
            ),
        },
    )
    output = tmp_path / "out"

    assert _scan(_job(), source, output) == 0
    assert ai.calls == []
    result = _read(output, "agents.json")
    entries = [row["entry"] for row in result["agents"]]
    assert entries == ["agents/social-post/server.mjs"]


@pytest.mark.parametrize(
    ("files",),
    [
        # 1. Express server calling Vercel AI generateText once (no gating agent framework dep)
        (
            {
                "app/package.json": json.dumps(
                    {
                        "name": "express-gen",
                        "private": True,
                        "scripts": {"start": "node server.mjs"},
                        "dependencies": {"ai": "^4.0.0", "express": "^4.19.0"},
                    }
                ),
                "app/server.mjs": (
                    "import express from 'express';\n"
                    "import { generateText } from 'ai';\n"
                    "const app = express();\n"
                    "app.post('/gen', () => generateText({ prompt: 'hi' }));\n"
                    "app.listen(3000);\n"
                ),
            },
        ),
        # 2. devDependencies-only agent framework with real server + import
        (
            {
                "app/package.json": json.dumps(
                    {
                        "name": "devdep-only",
                        "private": True,
                        "scripts": {"start": "node server.mjs"},
                        "dependencies": {"express": "^4.19.0"},
                        "devDependencies": {"@future-agi/omega-runtime": "^1.0.0"},
                    }
                ),
                "app/server.mjs": (
                    "import http from 'node:http';\n"
                    "import { createRuntime } from '@future-agi/omega-runtime';\n"
                    "const runtime = createRuntime({ name: 'dev-only' });\n"
                    "http.createServer((_req, res) => res.end(String(runtime))).listen(3000);\n"
                ),
            },
        ),
        # 3. Vite/React app with UI packages (@ai-sdk/react, @livekit/components-react)
        (
            {
                "ui/package.json": json.dumps(
                    {
                        "name": "web-ui",
                        "private": True,
                        "scripts": {"start": "node server.mjs"},
                        "dependencies": {
                            "@ai-sdk/react": "^1.0.0",
                            "@livekit/components-react": "^2.0.0",
                            "express": "^4.19.0",
                        },
                    }
                ),
                "ui/server.mjs": (
                    "import express from 'express';\n"
                    "const app = express();\n"
                    "app.use(express.static('dist'));\n"
                    "app.listen(3000);\n"
                ),
            },
        ),
        # 4. Published library with real createServer().listen() + runtime dep import
        (
            {
                "lib/package.json": json.dumps(
                    {
                        "name": "my-agent-lib",
                        "main": "index.mjs",
                        "exports": {".": "./index.mjs"},
                        "types": "index.d.ts",
                        "dependencies": {"@future-agi/omega-runtime": "^1.0.0"},
                    }
                ),
                "lib/index.mjs": (
                    "import http from 'node:http';\n"
                    "import { createRuntime } from '@future-agi/omega-runtime';\n"
                    "const runtime = createRuntime({ name: 'lib-bot' });\n"
                    "http.createServer((_req, res) => res.end(String(runtime))).listen(3000);\n"
                ),
            },
        ),
        # 5. MCP server importing @modelcontextprotocol/sdk/server
        (
            {
                "mcp/package.json": json.dumps(
                    {
                        "name": "my-mcp",
                        "private": True,
                        "scripts": {"start": "node server.mjs"},
                        "dependencies": {
                            "@future-agi/omega-runtime": "^1.0.0",
                            "@modelcontextprotocol/sdk": "^1.0.0",
                        },
                    }
                ),
                "mcp/server.mjs": (
                    "import { Server } from '@modelcontextprotocol/sdk/server/index.js';\n"
                    "import { agent } from '@future-agi/omega-runtime';\n"
                    "const s = new Server({ name: 't' });\n"
                    "s.listen(3000);\n"
                ),
            },
        ),
        # 6. Commented server call, TS method decl, and history.listen() never match
        (
            {
                "comments/package.json": json.dumps(
                    {
                        "name": "comment-only",
                        "private": True,
                        "scripts": {"start": "node server.ts"},
                        "dependencies": {"@future-agi/omega-runtime": "^1.0.0"},
                    }
                ),
                "comments/server.ts": (
                    "import { createRuntime } from '@future-agi/omega-runtime';\n"
                    "// http.createServer().listen(3000)\n"
                    "class Factory { createServer(): Promise<void> { return createRuntime({}); } }\n"
                    "history.listen(() => {});\n"
                ),
            },
        ),
        # 7. Unrelated sibling imports agent dep, but server entry never reaches it
        (
            {
                "split/package.json": json.dumps(
                    {
                        "name": "unrelated-server",
                        "private": True,
                        "scripts": {"start": "node server.mjs"},
                        "dependencies": {
                            "express": "^4.19.0",
                            "@future-agi/omega-runtime": "^1.0.0",
                        },
                    }
                ),
                "split/server.mjs": (
                    "import http from 'node:http';\n"
                    "http.createServer((_req, res) => res.end('ok')).listen(3000);\n"
                ),
                "split/unused_worker.mjs": (
                    "import { createRuntime } from '@future-agi/omega-runtime';\n"
                    "export const runtime = createRuntime({ name: 'unused' });\n"
                ),
            },
        ),
    ],
    ids=[
        "express-generateText",
        "devDependencies-only",
        "vite-react-ui",
        "published-library",
        "mcp-server",
        "comments-defs-history-listen",
        "unreachable-agent-import",
    ],
)
def test_free_code_walk_does_not_promote_non_agent_node_projects(
    tmp_path, ai, files
) -> None:
    """Non-agent Node servers, devDep-only apps, UI apps, libraries, MCP servers, and comments still ask the model."""
    source = _write(tmp_path / "source", files)
    ai.outcome = _outcome("none")
    output = tmp_path / "out"

    assert _scan(_job(), source, output) == 0
    assert len(ai.calls) == 1
    assert _read(output, "agents.json")["agents"] == []


def test_mixed_weak_python_and_node_server_still_asks_model(tmp_path, ai) -> None:
    """A Node server in a repo with a weak Python candidate does not suppress the model step."""
    source = _write(
        tmp_path / "source",
        {
            "py_app/app.py": (
                "from openai import OpenAI\n"
                "client = OpenAI()\n"
            ),
            "node_app/package.json": json.dumps(
                {
                    "name": "node-agent",
                    "private": True,
                    "scripts": {"start": "node server.mjs"},
                    "dependencies": {"@future-agi/omega-runtime": "^1.0.0"},
                }
            ),
            "node_app/server.mjs": (
                "import http from 'node:http';\n"
                "import { createRuntime } from '@future-agi/omega-runtime';\n"
                "const runtime = createRuntime({ name: 'x' });\n"
                "http.createServer((_req, res) => res.end(String(runtime))).listen(3000);\n"
            ),
        },
    )
    ai.outcome = _outcome("pairs", [("node_app", "node_app/server.mjs")])
    output = tmp_path / "out"

    assert _scan(_job(), source, output) == 0
    assert len(ai.calls) == 1


def test_free_code_walk_does_not_promote_plain_node_web_server_without_agent_dep(
    tmp_path, ai
) -> None:
    """A plain Node HTTP server with no agent framework dependency is not falsely promoted by the free walk."""
    source = _write(
        tmp_path / "source",
        {
            "web/package.json": json.dumps(
                {
                    "name": "plain-web-app",
                    "scripts": {"start": "node server.mjs"},
                    "dependencies": {"express": "^4.19.0"},
                }
            ),
            "web/server.mjs": (
                "import express from 'express';\n"
                "const app = express();\n"
                "app.listen(3000);\n"
            ),
        },
    )
    ai.outcome = _outcome("none")
    output = tmp_path / "out"

    assert _scan(_job(), source, output) == 0
    result = _read(output, "agents.json")
    assert result["agents"] == []
