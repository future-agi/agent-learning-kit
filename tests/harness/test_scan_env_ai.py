"""Tests for LLM-classified `required_env_names` in scan_env_ai, scan_ai, scan_document, and agent_scan."""

from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path
from typing import Any

import pytest

from fi.alk.harness import agent_scan, scan_ai, scan_env_ai, session, spend
from fi.alk.harness.backends import Call, ModelReply, Say, StageDone, ToolReturned
from fi.alk.harness.job import HarnessJob
from fi.alk.harness.scan_ai import AiOutcome
from fi.alk.harness.scan_document import Row, _wire_row, finish, wire_problems
from fi.alk.harness.scan_env_ai import EnvAiOutcome, _build_prompt, classify_required_envs, sanitize_required_env_names
from fi.alk.harness.scan_folders import FolderWord
from fi.alk.harness.scan_walk import Candidate, describe_entry

GEMINI = "gemini-fake-model"
SUBMIT_ENV = "mcp__scan_env__submit_required_envs"
SUBMIT_AGENTS = "mcp__scan__submit_agents"
FINISHED = ("done", StageDone(outcome="success", turns=1, cost_usd=0.002, models={GEMINI}))


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    retries = session.STAGE_IDLE_RETRIES
    monkeypatch.delenv("ALK_SPEND_JOURNAL", raising=False)
    monkeypatch.delenv("ALK_SCAN_ENV_MODEL", raising=False)
    monkeypatch.setattr(spend, "_path", None)
    monkeypatch.setenv("ALK_HARNESS_MODEL", GEMINI)
    yield
    session.STAGE_IDLE_RETRIES = retries
    spend._stages.clear()


class _FakeBackend:
    name = "fake"
    default_model = GEMINI

    def __init__(self, *steps: tuple, fail_open: bool = False):
        self.steps = steps
        self.fail_open = fail_open
        self.specs: list[Any] = []
        self.prompts: list[str] = []

    def create(self, spec):
        self.specs.append(spec)
        return _FakeSession(self, spec)

    def can_drive(self, model: str) -> bool:
        return True


class _FakeSession:
    def __init__(self, backend: _FakeBackend, spec) -> None:
        self._backend = backend
        self._spec = spec
        self._handlers = {
            f"mcp__{server_name}__{tool.name}": tool.handler
            for server_name, server in spec.servers.items()
            for tool in server.tools
        }

    async def start(self) -> None:
        if self._backend.fail_open:
            raise RuntimeError("session unavailable")

    async def stop(self) -> None:
        return None

    async def send(self, message: str) -> None:
        self._backend.prompts.append(message)

    async def interrupt(self) -> bool:
        return True

    async def resume(self, invocation_id: str) -> None:
        raise RuntimeError("not supported")

    async def replies(self):
        for step in self._backend.steps:
            kind = step[0]
            if kind == "call":
                name, args = step[1], step[2]
                yield ModelReply(parts=[Call(name=name, arguments=args, id="c1")])
                res = await self._handlers[name](args)
                yield ToolReturned(
                    id="c1",
                    is_error=bool(res.get("is_error")),
                    text="".join(p.get("text", "") for p in res.get("content", [])),
                )
            elif kind == "say":
                yield ModelReply(parts=[Say(text=step[1])], model=GEMINI)
            elif kind == "raise":
                raise step[1]
            elif kind == "done":
                yield step[1]


def _write(root: Path, files: dict[str, str]) -> Path:
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return root


def _row(
    entry: str,
    subfolder: str = "",
    env_names: tuple[str, ...] = ("OPENAI_API_KEY",),
    reads: tuple[tuple[str, str, str, int], ...] = (),
) -> Row:
    return Row(
        candidate=Candidate(
            entry=entry,
            subfolder=subfolder,
            sign="framework",
            side=False,
            builds=("langgraph",),
            build_may_stop="",
            partial=False,
            env_names=env_names,
            tools=1,
            prompt_files=0,
            evidence=(("builds langgraph", entry, 1),),
            env_reads=reads,
        ),
        framework={"name": "langgraph", "version": None, "label": None},
        finished=True,
        found_by_ai=False,
    )


def test_sanitize_required_env_names_filters_reserved_os_files_and_bad_names() -> None:
    cleaned = sanitize_required_env_names(
        [
            "OPENAI_API_KEY",
            "OPENAI_API_KEY",
            "FI_API_KEY",
            "FI_SECRET_KEY",
            "FI_BASE_URL",
            "HARNESS_OBSERVABILITY",
            "HARNESS_OBSERVABILITY_API_KEY",
            "HARNESS_OBSERVABILITY_SECRET_KEY",
            "HARNESS_OBSERVABILITY_URL",
            "HARNESS_OBSERVABILITY_PROJECT",
            "HARNESS_PLATFORM_API_KEY",
            "HARNESS_PLATFORM_WORKSPACE_ID",
            "SIMULATOR_TOKEN",
            "ALK_HARNESS_MODEL",
            "PATH",
            "HOME",
            "GOOGLE_APPLICATION_CREDENTIALS",
            "GOOGLE_APPLICATION_CREDENTIALS_JSON",
            "123_INVALID",
            "BAD-NAME",
            "SUPPORT_DB_URL",
        ]
    )
    assert cleaned == (
        "OPENAI_API_KEY",
        "FI_API_KEY",
        "FI_SECRET_KEY",
        "FI_BASE_URL",
        "SUPPORT_DB_URL",
    )


def test_build_prompt_is_secret_safe_and_never_includes_env_values(tmp_path: Path) -> None:
    repo = _write(
        tmp_path,
        {
            "support/agent.py": (
                "import os\n"
                "from langgraph.graph import StateGraph\n"
                "key = os.environ['ANTHROPIC_API_KEY']\n"
                "g = StateGraph(dict)\n"
            ),
            "support/.env": "ANTHROPIC_API_KEY=sk-live-secret-value-never-leak\n",
            "support/.env.example": "ANTHROPIC_API_KEY=example-placeholder-value\nSUPPORT_DB_URL=postgres://x\n",
            "support/credentials.json": '{"private_key": "super-secret-json"}\n',
            "support/secret_manager.py": "SECRET = 'hidden-secret-file' or ANTHROPIC_API_KEY\n",
        },
    )
    reads = (("ANTHROPIC_API_KEY", "unclear", "support/agent.py", 3),)
    prompt = _build_prompt(
        repo, [_row("support/agent.py", "support", ("ANTHROPIC_API_KEY",), reads)]
    )
    assert "`support/agent.py:3`" in prompt
    assert ">3: key = os.environ['ANTHROPIC_API_KEY']" in prompt
    assert "sk-live-secret-value-never-leak" not in prompt
    assert "example-placeholder-value" not in prompt
    assert "super-secret-json" not in prompt
    assert "hidden-secret-file" not in prompt


def test_classify_required_envs_submits_and_sanitizes_results(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _write(
        tmp_path,
        {
            "support/agent.py": "import os\nfrom langgraph.graph import StateGraph\nos.environ['SUPPORT_DB_URL']\nStateGraph(dict)\n",
            "billing/agent.py": "from crewai import Crew, Agent\nCrew(agents=[Agent(role='a', goal='b', backstory='c')])\n",
        },
    )
    backend = _FakeBackend(
        (
            "call",
            SUBMIT_ENV,
            {
                "agents": [
                    {
                        "entry": "support/agent.py",
                        "required_env_names": [
                            "OPENAI_API_KEY",
                            "SUPPORT_DB_URL",
                            "LOG_LEVEL",
                            "HARNESS_OBSERVABILITY_API_KEY",
                            "SIMULATOR_KEY",
                            "GOOGLE_APPLICATION_CREDENTIALS",
                        ],
                    },
                    {
                        "entry": "billing/agent.py",
                        "required_env_names": ["ANTHROPIC_API_KEY"],
                    },
                    {
                        "entry": "unknown/not_in_batch.py",
                        "required_env_names": ["IGNORED_KEY"],
                    },
                ]
            },
        ),
        FINISHED,
    )
    monkeypatch.setattr(session, "resolve", lambda *a, **k: backend)
    monkeypatch.setenv("ALK_SCAN_ENV_MODEL", "gemini-2.5-flash-lite")

    turns = []
    outcome = asyncio.run(
        classify_required_envs(
            repo,
            [
                _row(
                    "support/agent.py",
                    "support",
                    ("OPENAI_API_KEY", "SUPPORT_DB_URL", "LOG_LEVEL"),
                    (
                        ("OPENAI_API_KEY", "unclear", "support/agent.py", 1),
                        ("SUPPORT_DB_URL", "unclear", "support/agent.py", 3),
                        ("LOG_LEVEL", "optional", "support/agent.py", 1),
                    ),
                ),
                _row(
                    "billing/agent.py",
                    "billing",
                    ("ANTHROPIC_API_KEY",),
                    (("ANTHROPIC_API_KEY", "unclear", "billing/agent.py", 1),),
                ),
            ],
            seconds=20.0,
            on_turn_end=lambda: turns.append(1),
        )
    )

    assert outcome.complete is True
    assert outcome.required_by_entry == {
        "support/agent.py": ("OPENAI_API_KEY", "SUPPORT_DB_URL"),
        "billing/agent.py": ("ANTHROPIC_API_KEY",),
    }
    assert turns == [1]
    assert backend.specs[0].model == "gemini-2.5-flash-lite"
    assert list(backend.specs[0].servers) == ["scan_env"]
    assert backend.specs[0].max_turns == scan_env_ai.MAX_TURNS <= 2


def test_classify_required_envs_degrades_gracefully_when_session_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _write(tmp_path, {"agent.py": "from langgraph.graph import StateGraph\nStateGraph(dict)\n"})
    backend = _FakeBackend(fail_open=True)
    monkeypatch.setattr(session, "resolve", lambda *a, **k: backend)

    outcome = asyncio.run(
        classify_required_envs(
            repo,
            [_row("agent.py", reads=(("KEY", "unclear", "agent.py", 1),))],
            seconds=10.0,
            on_turn_end=lambda: None,
        )
    )
    assert outcome == EnvAiOutcome({}, complete=False)
    assert len(backend.specs) == 1


def test_scan_ai_submit_agents_captures_required_env_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _write(
        tmp_path,
        {
            "web/src/agent.ts": "export const agent = {};\n",
        },
    )
    backend = _FakeBackend(
        (
            "call",
            SUBMIT_AGENTS,
            {
                "agents": [
                    {
                        "folder": "web",
                        "entry": "web/src/agent.ts",
                        "required_env_names": [
                            "OPENAI_API_KEY",
                            "FI_API_KEY",
                            "HARNESS_OBSERVABILITY_SECRET_KEY",
                            "STRIPE_KEY",
                        ],
                    }
                ]
            },
        ),
        FINISHED,
    )
    monkeypatch.setattr(session, "resolve", lambda *a, **k: backend)

    outcome = asyncio.run(
        scan_ai.run_ai_step(repo, hints="none", seconds=20.0, on_turn_end=lambda: None)
    )
    assert outcome.kind == "pairs"
    assert outcome.pairs == (("web", "web/src/agent.ts"),)
    assert outcome.required_envs == {
        "web/src/agent.ts": ("OPENAI_API_KEY", "FI_API_KEY", "STRIPE_KEY")
    }


def test_scan_document_keeps_only_read_required_env_names_and_validates() -> None:
    row = Row(
        candidate=_row(
            "app/agent.py",
            "app",
            env_names=("LOG_LEVEL", "OPENAI_API_KEY"),
            reads=(
                ("LOG_LEVEL", "optional", "app/agent.py", 2),
                ("OPENAI_API_KEY", "unclear", "app/agent.py", 3),
            ),
        ).candidate,
        framework={"name": "langgraph", "version": None, "label": None},
        finished=True,
        found_by_ai=False,
        required_env_names=("OPENAI_API_KEY", "NEW_REQUIRED_KEY", "HARNESS_OBSERVABILITY_API_KEY"),
    )
    body, dropped = finish(
        rows=[row],
        root_name="app",
        commit_sha="a" * 40,
        truncated=False,
        error=None,
    )
    assert dropped is False
    doc = json.loads(body)
    assert wire_problems(doc) == []
    agent = doc["agents"][0]
    assert agent["env_names"] == ["LOG_LEVEL", "OPENAI_API_KEY"]
    assert agent["required_env_names"] == ["OPENAI_API_KEY"]


def test_agent_scan_reuses_find_agents_required_envs_without_second_llm_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _write(
        tmp_path / "src",
        {
            "web/src/agent.ts": (
                "const openai = process.env.OPENAI_API_KEY;\n"
                "const slack = process.env.SLACK_BOT_TOKEN;\n"
                "export const agent = {};\n"
            ),
        },
    )
    out = tmp_path / "out"
    out.mkdir()

    class _Checker:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return None

        def check(self, source, subfolder, *, deadline, clock=None):
            return FolderWord({"name": "none", "version": None, "label": None}, finished=True)

    env_calls = []

    async def _fake_find(*a, **k):
        return AiOutcome(
            "pairs",
            (("web", "web/src/agent.ts"),),
            0,
            True,
            False,
            "",
            0,
            {"web/src/agent.ts": ("OPENAI_API_KEY", "SLACK_BOT_TOKEN")},
        )

    async def _fake_env(source, rows, *, seconds, on_turn_end):
        env_calls.append([r.candidate.entry for r in rows])
        return EnvAiOutcome({}, complete=True)

    monkeypatch.setattr(agent_scan, "FolderChecker", lambda: _Checker())
    monkeypatch.setattr(agent_scan, "run_ai_step", _fake_find)
    monkeypatch.setattr(agent_scan, "classify_required_envs", _fake_env)

    job = HarnessJob.model_validate(
        {
            "schema_version": "futureagi.harness-job.v1",
            "job_id": "job",
            "run_id": "run",
            "execution": "hosted",
            "source": {
                "kind": "github",
                "visibility": "public",
                "repository": "acme/ts-agent",
                "commit_sha": "a" * 40,
            },
            "runtime": {"isolation": "dedicated_vm"},
            "agent": {"connector": "auto"},
        }
    )

    assert asyncio.run(agent_scan._work(job, repo, out)) == 0
    # Zero second LLM call because find_agents already returned required_env_names!
    assert env_calls == []
    doc = json.loads((out / "agents.json").read_text(encoding="utf-8"))
    assert doc["status"] == "found"
    assert doc["agents"][0]["required_env_names"] == [
        "OPENAI_API_KEY",
        "SLACK_BOT_TOKEN",
    ]
    assert set(doc["agents"][0]["required_env_names"]).issubset(
        set(doc["agents"][0]["env_names"])
    )


HARDCODED_KEY = "sk-proj-HARDCODEDsecretvalue1234567890abcdef"


def test_build_prompt_masks_keys_written_into_the_entry_and_its_neighbours(
    tmp_path: Path,
) -> None:
    repo = _write(
        tmp_path,
        {
            "agent.py": (
                "from langgraph.graph import StateGraph\n"
                f'client = OpenAI(api_key="{HARDCODED_KEY}")\n'
                "StateGraph(dict)\n"
            ),
            "settings.py": f'api_key = "{HARDCODED_KEY}"\nmodel = os.getenv("MODEL_NAME")\n',
        },
    )

    prompt = _build_prompt(
        repo, [_row("agent.py", reads=(("MODEL_NAME", "unclear", "settings.py", 2),))]
    )

    assert "settings.py" in prompt
    assert HARDCODED_KEY not in prompt


def test_a_code_file_that_links_outside_the_source_or_to_the_real_env_is_not_read(
    tmp_path: Path,
) -> None:
    outside_repo = _write(
        tmp_path / "outside", {"agent.py": "import os\nos.environ['X']\n"}
    )
    notes = tmp_path / "outside_notes.py"
    notes.write_text("X = 'LEAKED_OUTSIDE_NAME hunter2'\n")
    os.symlink(notes, outside_repo / "settings.py")
    env_repo = _write(
        tmp_path / "env",
        {
            "agent.py": "import os\nos.environ['X']\n",
            ".env": "X=1\nREAL_ENV_ONLY_NAME=sk-live-123\n",
        },
    )
    os.symlink(env_repo / ".env", env_repo / "config.yaml")

    outside_prompt = _build_prompt(
        outside_repo,
        [_row("agent.py", reads=(("X", "unclear", "settings.py", 1),))],
    )
    env_prompt = _build_prompt(
        env_repo, [_row("agent.py", reads=(("X", "unclear", "config.yaml", 1),))]
    )

    assert "LEAKED_OUTSIDE_NAME" not in outside_prompt
    assert "REAL_ENV_ONLY_NAME" not in env_prompt
    assert "sk-live-123" not in env_prompt


def test_build_prompt_lists_the_files_once_and_stops_at_its_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for folder in range(400):
        for number in range(10):
            _write(tmp_path, {f"pkg/d{folder:04d}/f{number}.txt": "x"})
    _write(tmp_path, {"agent.py": "import os\nos.environ['OPENAI_API_KEY']\n"})
    walks: list[int] = []
    listed: list[int] = []
    real_walk = os.walk

    def counting_walk(*args, **kwargs):
        walks.append(1)
        for dirpath, dirnames, filenames in real_walk(*args, **kwargs):
            listed.append(len(filenames))
            yield dirpath, dirnames, filenames

    monkeypatch.setattr(scan_env_ai.os, "walk", counting_walk)

    reads = (("OPENAI_API_KEY", "unclear", "agent.py", 2),)
    _build_prompt(tmp_path, [_row("agent.py", reads=reads) for _ in range(10)])

    assert len(walks) == 1
    assert sum(listed) < scan_env_ai._MAX_LISTED_FILES + 20


def test_build_prompt_shows_each_unclear_name_at_most_three_times(tmp_path: Path) -> None:
    _write(
        tmp_path,
        {
            "agent.py": "from langgraph.graph import StateGraph\nStateGraph(dict)\n",
            **{f"mod{number}.py": "import os\nos.getenv('SHARED_KEY')\n" for number in range(10)},
        },
    )

    prompt = _build_prompt(
        tmp_path, [_row("agent.py", reads=(("SHARED_KEY", "unclear", "mod0.py", 2),))]
    )

    assert prompt.count(">2: os.getenv('SHARED_KEY')") == scan_env_ai._PLACES_PER_NAME
    assert "`mod0.py:2`" in prompt


def test_build_prompt_searches_no_file_once_the_clock_is_spent(tmp_path: Path) -> None:
    _write(
        tmp_path,
        {
            "agent.py": "from langgraph.graph import StateGraph\nStateGraph(dict)\n",
            "mod.py": "import os\nos.getenv('KEY')\n",
        },
    )

    prompt = _build_prompt(
        tmp_path,
        [_row("agent.py", reads=(("KEY", "unclear", "", 0),))],
        deadline=time.monotonic() - 1,
    )

    assert "mod.py" not in prompt
    assert "### Agent: `agent.py`" in prompt
    assert "#### `KEY`" in prompt


class _HungStage:
    opened = 0

    def __init__(self, spec, *, name, on_turn_end):
        self.done = []

    def forbidden_models(self):
        return set()

    async def __aenter__(self):
        type(self).opened += 1
        await asyncio.sleep(0.2)
        return self

    async def say(self, prompt):
        await asyncio.sleep(3600)

    async def interrupt_response(self):
        await asyncio.sleep(3600)

    async def __aexit__(self, *exc):
        await asyncio.sleep(3600)


def test_no_batch_starts_once_the_whole_budget_is_spent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(scan_env_ai, "OPEN_SECONDS", 0.3)
    monkeypatch.setattr(scan_ai, "INTERRUPT_SECONDS", 0.1)
    monkeypatch.setattr(scan_ai, "SPEND_WAIT_SECONDS", 0.6)
    monkeypatch.setattr(scan_ai, "CANCEL_SECONDS", 0.05)
    monkeypatch.setattr(scan_ai, "EXIT_SECONDS", 0.1)
    monkeypatch.setattr(_HungStage, "opened", 0)
    monkeypatch.setattr(scan_env_ai, "_EnvStage", _HungStage)
    _write(tmp_path, {"a.py": "x = 1\n"})

    outcome = asyncio.run(
        classify_required_envs(
            tmp_path,
            [
                _row(f"a{number}.py", reads=(("KEY", "unclear", "a.py", 1),))
                for number in range(50)
            ],
            seconds=0.5,
            on_turn_end=lambda: None,
        )
    )

    assert _HungStage.opened == 1
    assert outcome == EnvAiOutcome({}, complete=False)


def test_every_required_env_cleaner_drops_os_and_credential_file_names(
    tmp_path: Path,
) -> None:
    names = [
        "GOOGLE_APPLICATION_CREDENTIALS",
        "PATH",
        "HARNESS_OBSERVABILITY_API_KEY",
        "OPENAI_API_KEY",
    ]
    _write(tmp_path, {"app/agent.py": "x = 1\n"})

    from_model = scan_ai._required_envs_for_kept(
        str(tmp_path),
        ("./",),
        [{"entry": "app/agent.py", "required_env_names": names}],
        (("app", "app/agent.py"),),
    )
    row = Row(
        candidate=_row(
            "app/agent.py",
            "app",
            env_names=("OPENAI_API_KEY",),
            reads=(("OPENAI_API_KEY", "unclear", "app/agent.py", 1),),
        ).candidate,
        framework={"name": "langgraph", "version": None, "label": None},
        finished=True,
        found_by_ai=False,
        required_env_names=tuple(names),
    )
    body, _ = finish(
        rows=[row], root_name="app", commit_sha="a" * 40, truncated=False, error=None
    )

    assert sanitize_required_env_names(names) == ("OPENAI_API_KEY",)
    assert from_model == {"app/agent.py": ("OPENAI_API_KEY",)}
    assert json.loads(body)["agents"][0]["required_env_names"] == ["OPENAI_API_KEY"]


def _model_row(
    root: Path, entry: str, folder: str, names: list[str]
) -> dict[str, Any]:
    from_model = scan_ai._required_envs_for_kept(
        str(root),
        ("./",),
        [{"entry": entry, "required_env_names": names}],
        ((folder, entry),),
    )
    candidate = describe_entry(root, entry, folder, deadline=time.monotonic() + 60)
    assert candidate is not None
    row = Row(
        candidate=candidate,
        framework={"name": "none", "version": None, "label": None},
        finished=True,
        found_by_ai=True,
        required_env_names=from_model[entry],
    )
    return _wire_row(row, name=folder, shares=False)


def test_model_required_names_the_code_never_reads_are_not_added(
    tmp_path: Path,
) -> None:
    _write(tmp_path, {"web/src/agent.ts": "export const agent = {};\n"})

    agent = _model_row(
        tmp_path, "web/src/agent.ts", "web", ["OPENAI_API_KEY", "UNREAD_VAR"]
    )

    assert "OPENAI_API_KEY" not in agent["env_names"]
    assert "UNREAD_VAR" not in agent["env_names"]
    assert agent["required_env_names"] == []


def test_a_name_the_code_reads_and_the_model_marks_required_is_kept(
    tmp_path: Path,
) -> None:
    _write(
        tmp_path,
        {
            "web/src/agent.ts": (
                "const slack = process.env.SLACK_BOT_TOKEN;\n"
                "export const agent = {};\n"
            )
        },
    )

    agent = _model_row(
        tmp_path, "web/src/agent.ts", "web", ["SLACK_BOT_TOKEN", "UNREAD_VAR"]
    )

    assert agent["env_names"] == ["SLACK_BOT_TOKEN"]
    assert agent["required_env_names"] == ["SLACK_BOT_TOKEN"]


def test_no_model_is_asked_when_no_agent_has_an_unclear_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = _FakeBackend(FINISHED)
    monkeypatch.setattr(session, "resolve", lambda *a, **k: backend)
    reads = (
        ("DB_URL", "required", "agent.py", 3),
        ("PORT", "optional", "agent.py", 4),
    )

    outcome = asyncio.run(
        classify_required_envs(
            tmp_path,
            [_row("agent.py", env_names=("DB_URL", "PORT"), reads=reads)],
            seconds=20.0,
            on_turn_end=lambda: None,
        )
    )

    assert outcome == EnvAiOutcome({}, complete=True)
    assert backend.specs == []


def test_the_prompt_sends_only_unclear_names_with_their_lines_past_the_entry_head(
    tmp_path: Path,
) -> None:
    _write(
        tmp_path,
        {
            "app/agent.py": "from langgraph.graph import StateGraph\n"
            + "x = 1\n" * 300
            + "token = os.getenv('TOOL_TOKEN')\n",
            "app/tools.py": "import os\n\n\nTOKEN = os.environ.get('TOOL_TOKEN')\n",
        },
    )
    reads = (
        ("DB_URL", "required", "app/agent.py", 2),
        ("PORT", "optional", "app/agent.py", 3),
        ("TOOL_TOKEN", "unclear", "app/agent.py", 302),
    )

    prompt = _build_prompt(
        tmp_path, [_row("app/agent.py", "app", ("DB_URL", "PORT", "TOOL_TOKEN"), reads)]
    )

    assert "- names to classify: TOOL_TOKEN\n" in prompt
    assert "- already required by the code rules: DB_URL\n" in prompt
    assert "PORT" not in prompt
    assert "`app/agent.py:302`" in prompt
    assert ">302: token = os.getenv('TOOL_TOKEN')" in prompt
    assert " 299: x = 1" in prompt
    assert "`app/tools.py:4`" in prompt
    assert ">4: TOKEN = os.environ.get('TOOL_TOKEN')" in prompt


def _scan_document(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, files: dict[str, str], fake_env: Any
) -> dict[str, Any]:
    repo = _write(tmp_path / "src", files)
    out = tmp_path / "out"
    out.mkdir()

    class _Checker:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return None

        def check(self, source, subfolder, *, deadline, clock=None):
            return FolderWord({"name": "langgraph", "version": None, "label": None}, finished=True)

    async def _no_find(*a, **k):
        raise AssertionError("the walk found the agent; no find step runs")

    monkeypatch.setattr(agent_scan, "FolderChecker", lambda: _Checker())
    monkeypatch.setattr(agent_scan, "run_ai_step", _no_find)
    monkeypatch.setattr(agent_scan, "classify_required_envs", fake_env)
    job = HarnessJob.model_validate(
        {
            "schema_version": "futureagi.harness-job.v1",
            "job_id": "job",
            "run_id": "run",
            "execution": "hosted",
            "source": {
                "kind": "github",
                "visibility": "public",
                "repository": "acme/agent",
                "commit_sha": "a" * 40,
            },
            "runtime": {"isolation": "dedicated_vm"},
            "agent": {"connector": "auto"},
        }
    )
    assert asyncio.run(agent_scan._work(job, repo, out)) == 0
    document = json.loads((out / "agents.json").read_text(encoding="utf-8"))
    assert wire_problems(document) == []
    return document


RULE_AND_UNCLEAR = {
    "agent.py": "import os\n"
    "from langgraph.graph import StateGraph\n"
    "DB_URL = os.environ['DB_URL']\n"
    "MAYBE = os.getenv('MAYBE_KEY')\n"
    "PORT = os.getenv('PORT', '8080')\n"
    "StateGraph(dict)\n",
}


def test_a_model_that_times_out_leaves_the_rule_required_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[tuple[str, ...]] = []

    async def _timed_out(source, rows, *, seconds, on_turn_end):
        asked.extend(row.candidate.unclear_env for row in rows)
        return EnvAiOutcome({}, complete=False)

    document = _scan_document(tmp_path, monkeypatch, RULE_AND_UNCLEAR, _timed_out)

    [agent] = document["agents"]
    assert asked == [("MAYBE_KEY",)]
    assert agent["required_env_names"] == ["DB_URL"]
    assert set(agent["env_names"]) == {"DB_URL", "MAYBE_KEY", "PORT"}


def test_the_model_adds_to_the_rule_required_names_and_never_drops_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _answer(source, rows, *, seconds, on_turn_end):
        return EnvAiOutcome({"agent.py": ("MAYBE_KEY",)}, complete=True)

    document = _scan_document(tmp_path, monkeypatch, RULE_AND_UNCLEAR, _answer)

    assert document["agents"][0]["required_env_names"] == ["DB_URL", "MAYBE_KEY"]


def test_an_agent_with_no_unclear_name_skips_the_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _never(source, rows, *, seconds, on_turn_end):
        raise AssertionError("no unclear name, so no model call")

    files = {
        "agent.py": "import os\nfrom langgraph.graph import StateGraph\n"
        "os.environ['DB_URL']\nos.getenv('PORT', '1')\nStateGraph(dict)\n"
    }
    document = _scan_document(tmp_path, monkeypatch, files, _never)

    assert document["agents"][0]["required_env_names"] == ["DB_URL"]


PEM_BODY = [
    f"MIIEvgIBADANBgkqhkiG9w0BAQEFAASCBK{number:02d}DummyBase64LinePayload"
    for number in range(12)
]


def test_a_key_past_the_line_cut_is_masked_before_the_line_is_cut(
    tmp_path: Path,
) -> None:
    key = "sk-proj-" + "A1b2C3d4E5" * 5
    _write(
        tmp_path,
        {
            "agent.py": "import os\n"
            f'note = "{"a" * 270} {key}"\n'
            'url = os.getenv("SERVICE_URL")\n'
        },
    )

    prompt = _build_prompt(
        tmp_path, [_row("agent.py", reads=(("SERVICE_URL", "unclear", "agent.py", 3),))]
    )

    assert '>3: url = os.getenv("SERVICE_URL")' in prompt
    assert "sk-proj-A1b2" not in prompt


@pytest.mark.parametrize("read_first", [False, True])
def test_a_key_block_cut_by_the_window_is_masked_and_line_numbers_hold(
    tmp_path: Path, read_first: bool
) -> None:
    block = [
        'PEM = """',
        "-----BEGIN PRIVATE KEY-----",
        *PEM_BODY,
        "-----END PRIVATE KEY-----",
        '"""',
    ]
    read = 'url = os.getenv("SERVICE_URL")'
    lines = [read, *block] if read_first else [*block, read]
    _write(tmp_path, {"agent.py": "\n".join(lines) + "\n"})
    line = lines.index(read) + 1

    prompt = _build_prompt(
        tmp_path,
        [_row("agent.py", reads=(("SERVICE_URL", "unclear", "agent.py", line),))],
    )

    assert f">{line}: {read}" in prompt
    assert "DummyBase64LinePayload" not in prompt


def test_a_symlinked_folder_or_file_inside_the_source_is_not_read(
    tmp_path: Path,
) -> None:
    _write(
        tmp_path,
        {
            "secrets/config.yaml": "SERVICE_URL: https://internal.invalid\nADMIN: x1y2z3\n",
            "real/notes.py": "SERVICE_URL = 'kept-out'\n",
        },
    )
    os.symlink(tmp_path / "secrets", tmp_path / "app")
    os.symlink(tmp_path / "real" / "notes.py", tmp_path / "link.py")

    assert scan_env_ai._read_safe_text(tmp_path, "app/config.yaml") is None
    assert scan_env_ai._read_safe_text(tmp_path, "link.py") is None
    assert (
        scan_env_ai._read_safe_text(tmp_path, "real/notes.py")
        == "SERVICE_URL = 'kept-out'\n"
    )
    files = scan_env_ai._PromptFiles(tmp_path, frozenset({"SERVICE_URL"}))
    assert files.listing("app") == ()
    assert files.listing("real") == ("real/notes.py",)


def test_a_hard_link_or_a_pipe_is_not_read(tmp_path: Path) -> None:
    _write(
        tmp_path,
        {
            "agent.py": 'import os\nurl = os.getenv("SERVICE_URL")\n',
            ".env": "SERVICE_URL=https://internal.invalid\nRAW_VALUE=custom_unprefixed_val\n",
        },
    )
    os.link(tmp_path / ".env", tmp_path / "settings.yaml")
    os.mkfifo(tmp_path / "pipe.py")

    assert scan_env_ai._read_safe_text(tmp_path, "settings.yaml") is None
    assert scan_env_ai._read_safe_text(tmp_path, "pipe.py") is None
    prompt = _build_prompt(
        tmp_path, [_row("agent.py", reads=(("SERVICE_URL", "unclear", "agent.py", 2),))]
    )
    assert "custom_unprefixed_val" not in prompt


def test_reading_a_file_does_not_depend_on_the_working_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    _write(repo, {"agent.py": 'import os\nurl = os.getenv("SERVICE_URL")\n'})
    claude = tmp_path / ".claude"
    claude.mkdir()
    monkeypatch.chdir(claude)

    text = scan_env_ai._read_safe_text(repo, "agent.py")

    assert text is not None and "SERVICE_URL" in text


@pytest.mark.parametrize(
    "steps",
    [
        (("raise", RuntimeError("upstream stream reset")),),
        (("raise", session.StageIdleTimeout("classify_env produced no event")),),
        (("say", "thinking"),),
    ],
    ids=["stream_error", "idle", "no_stage_done"],
)
def test_a_turn_with_no_bill_marks_the_cost_incomplete(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    steps: tuple,
) -> None:
    _write(tmp_path, {"agent.py": "import os\nos.getenv('MAYBE_KEY')\n"})
    backend = _FakeBackend(*steps)
    monkeypatch.setattr(session, "resolve", lambda *a, **k: backend)

    with caplog.at_level("WARNING", logger=scan_env_ai.logger.name):
        outcome = asyncio.run(
            classify_required_envs(
                tmp_path,
                [_row("agent.py", reads=(("MAYBE_KEY", "unclear", "agent.py", 2),))],
                seconds=5.0,
                on_turn_end=lambda: None,
            )
        )

    assert outcome == EnvAiOutcome({}, complete=False)
    if steps[0][0] == "raise":
        assert any("Traceback" in (record.exc_text or "") for record in caplog.records)


def test_a_session_that_does_not_open_is_logged_with_its_trace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    backend = _FakeBackend(fail_open=True)
    monkeypatch.setattr(session, "resolve", lambda *a, **k: backend)

    with caplog.at_level("WARNING", logger=scan_env_ai.logger.name):
        outcome = asyncio.run(
            classify_required_envs(
                tmp_path,
                [_row("agent.py", reads=(("KEY", "unclear", "agent.py", 1),))],
                seconds=5.0,
                on_turn_end=lambda: None,
            )
        )

    assert outcome == EnvAiOutcome({}, complete=False)
    assert any("Traceback" in (record.exc_text or "") for record in caplog.records)


def test_a_forbidden_model_stops_the_batches_after_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(tmp_path, {"a.py": "import os\nos.getenv('MAYBE_KEY')\n"})
    billed = StageDone(
        outcome="success", turns=1, cost_usd=0.05, models={"claude-sonnet-4-6"}
    )
    backend = _FakeBackend(("done", billed))
    monkeypatch.setattr(session, "resolve", lambda *a, **k: backend)

    outcome = asyncio.run(
        classify_required_envs(
            tmp_path,
            [
                _row(f"a{number}.py", reads=(("MAYBE_KEY", "unclear", "a.py", 2),))
                for number in range(25)
            ],
            seconds=30.0,
            on_turn_end=lambda: None,
        )
    )

    assert len(backend.specs) == 1
    assert outcome.forbidden is True
    assert outcome.required_by_entry == {}
