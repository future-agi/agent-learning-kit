"""Tests for LLM-classified `required_env_names` in scan_env_ai, scan_ai, scan_document, and agent_scan."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from fi.alk.harness import agent_scan, scan_ai, session, spend
from fi.alk.harness.backends import Call, ModelReply, Say, StageDone, ToolReturned
from fi.alk.harness.job import HarnessJob
from fi.alk.harness.scan_ai import AiOutcome
from fi.alk.harness.scan_document import Row, finish, wire_problems
from fi.alk.harness.scan_env_ai import EnvAiOutcome, _build_prompt, classify_required_envs, sanitize_required_env_names
from fi.alk.harness.scan_folders import FolderWord
from fi.alk.harness.scan_walk import Candidate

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
            elif kind == "done":
                yield step[1]


def _write(root: Path, files: dict[str, str]) -> Path:
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return root


def _row(entry: str, subfolder: str = "", env_names: tuple[str, ...] = ("OPENAI_API_KEY",)) -> Row:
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
            "HARNESS_PLATFORM_API_KEY",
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
    assert cleaned == ("OPENAI_API_KEY", "SUPPORT_DB_URL")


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
            "support/secret_manager.py": "SECRET = 'hidden-secret-file'\n",
        },
    )
    prompt = _build_prompt(repo, [_row("support/agent.py", "support", ("ANTHROPIC_API_KEY",))])
    assert "ANTHROPIC_API_KEY" in prompt
    assert "SUPPORT_DB_URL" in prompt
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
                            "FI_API_KEY",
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
            [_row("support/agent.py", "support"), _row("billing/agent.py", "billing")],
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


def test_classify_required_envs_degrades_gracefully_when_session_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _write(tmp_path, {"agent.py": "from langgraph.graph import StateGraph\nStateGraph(dict)\n"})
    backend = _FakeBackend(fail_open=True)
    monkeypatch.setattr(session, "resolve", lambda *a, **k: backend)

    outcome = asyncio.run(
        classify_required_envs(repo, [_row("agent.py")], seconds=10.0, on_turn_end=lambda: None)
    )
    assert outcome == EnvAiOutcome({}, complete=True)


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
                        "required_env_names": ["OPENAI_API_KEY", "FI_SECRET_KEY", "STRIPE_KEY"],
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
    assert outcome.required_envs == {"web/src/agent.ts": ("OPENAI_API_KEY", "STRIPE_KEY")}


def test_scan_document_merges_required_env_names_into_env_names_and_validates() -> None:
    row = Row(
        candidate=_row("app/agent.py", "app", env_names=("LOG_LEVEL", "OPENAI_API_KEY")).candidate,
        framework={"name": "langgraph", "version": None, "label": None},
        finished=True,
        found_by_ai=False,
        required_env_names=("OPENAI_API_KEY", "NEW_REQUIRED_KEY", "FI_API_KEY"),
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
    assert agent["required_env_names"] == ["OPENAI_API_KEY", "NEW_REQUIRED_KEY"]
    assert set(agent["required_env_names"]).issubset(set(agent["env_names"]))
    assert "FI_API_KEY" not in agent["required_env_names"]


def test_agent_scan_reuses_find_agents_required_envs_without_second_llm_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _write(
        tmp_path / "src",
        {
            "web/src/agent.ts": "export const agent = {};\n",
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
    assert doc["agents"][0]["required_env_names"] == ["OPENAI_API_KEY", "SLACK_BOT_TOKEN"]
    assert set(doc["agents"][0]["required_env_names"]).issubset(set(doc["agents"][0]["env_names"]))
