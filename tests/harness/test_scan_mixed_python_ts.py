"""Regression tests for mixed Python + TypeScript/JavaScript agent discovery."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace

from fi.alk.harness import agent_scan
from fi.alk.harness.job import HarnessJob
from fi.alk.harness.scan_ai import AiOutcome
from fi.alk.harness.scan_walk import walk_repo

COMMIT = "a" * 40


def _write_files(root: Path, files: dict[str, str]) -> Path:
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return root


def _hosted_job() -> HarnessJob:
    return HarnessJob.model_validate(
        {
            "job_id": "job-mixed-scan",
            "run_id": "run-mixed-scan",
            "execution": "hosted",
            "source": {
                "kind": "github",
                "visibility": "public",
                "repository": "acme/mixed-agents",
                "commit_sha": COMMIT,
            },
            "runtime": {"isolation": "dedicated_vm"},
            "agent": {"connector": "auto"},
        }
    )


def _langchain_python_files() -> dict[str, str]:
    return {
        "ingest/pyproject.toml": (
            '[project]\nname = "ingest"\ndependencies = ["langchain"]\n'
        ),
        "ingest/pipeline.py": (
            "from langchain.agents import create_react_agent\n"
            "def run_agent(llm, tools, prompt):\n"
            "    return create_react_agent(llm, tools, prompt)\n"
        ),
    }


def test_mixed_repo_python_framework_and_vercel_ts_lists_both_without_extra_ai(
    tmp_path: Path,
) -> None:
    _write_files(
        tmp_path,
        {
            **_langchain_python_files(),
            "agent-ts/package.json": (
                '{"name": "agent-ts", "main": "src/index.ts", '
                '"dependencies": {"ai": "^4.0.0"}}\n'
            ),
            "agent-ts/src/index.ts": (
                'import { generateText, tool } from "ai";\n'
                "export async function respond(prompt: string) {\n"
                '  return generateText({ model: "gpt-4o", prompt, '
                'tools: { lookup: tool({ description: "x", execute: async () => "ok" }) } });\n'
                "}\n"
            ),
        },
    )

    walk = walk_repo(tmp_path, deadline=time.monotonic() + 30.0)
    entries = {candidate.entry for candidate in walk.agents}
    assert entries == {"ingest/pipeline.py", "agent-ts/src/index.ts"}
    assert walk.unrepresented_js_agent_project is False


def test_mixed_repo_python_framework_and_raw_openai_ts_flags_unrepresented_js(
    tmp_path: Path,
) -> None:
    _write_files(
        tmp_path,
        {
            **_langchain_python_files(),
            "agent-ts/package.json": (
                '{"name": "agent-ts", "main": "src/index.ts", '
                '"dependencies": {"openai": "^4.0.0"}}\n'
            ),
            "agent-ts/src/index.ts": (
                'import OpenAI from "openai";\n'
                "const client = new OpenAI();\n"
                "export async function runAgent(prompt: string) {\n"
                "  return client.chat.completions.create({\n"
                '    model: "gpt-4o",\n'
                '    messages: [{ role: "user", content: prompt }],\n'
                "  });\n"
                "}\n"
            ),
        },
    )

    walk = walk_repo(tmp_path, deadline=time.monotonic() + 30.0)
    assert [c.entry for c in walk.agents] == ["ingest/pipeline.py"]
    assert walk.only_weak_outside_side is False
    assert walk.unrepresented_js_agent_project is True


def test_agent_scan_asks_model_and_lists_both_for_mixed_python_and_raw_ts(
    tmp_path: Path, monkeypatch
) -> None:
    source = _write_files(
        tmp_path / "repo",
        {
            **_langchain_python_files(),
            "agent-ts/package.json": (
                '{"name": "agent-ts", "main": "src/index.ts", '
                '"dependencies": {"openai": "^4.0.0"}}\n'
            ),
            "agent-ts/src/index.ts": (
                'import OpenAI from "openai";\n'
                "const client = new OpenAI();\n"
                "export async function runAgent(prompt: string) {\n"
                "  return client.chat.completions.create({\n"
                '    model: "gpt-4o",\n'
                '    messages: [{ role: "user", content: prompt }],\n'
                "  });\n"
                "}\n"
            ),
        },
    )
    output = tmp_path / "out"
    output.mkdir()

    ai_calls: list[dict] = []

    async def _fake_ai(src, *, hints, seconds, on_turn_end=None):
        ai_calls.append({"source": src, "hints": hints, "seconds": seconds})
        return AiOutcome(
            kind="ok",
            pairs=(("agent-ts", "agent-ts/src/index.ts"),),
            refused=(),
            retryable=False,
            message="",
            complete=True,
        )

    async def _fake_env_ai(src, rows, *, seconds, on_turn_end=None):
        return SimpleNamespace(required_by_entry={}, complete=True, forbidden=False)

    monkeypatch.setattr(agent_scan, "run_ai_step", _fake_ai)
    monkeypatch.setattr(agent_scan, "classify_required_envs", _fake_env_ai)

    exit_code = asyncio.run(agent_scan._work(_hosted_job(), source, output))
    assert exit_code == 0
    assert len(ai_calls) == 1

    doc = json.loads((output / "agents.json").read_text(encoding="utf-8"))
    listed_entries = {row["entry"] for row in doc["agents"]}
    assert "ingest/pipeline.py" in listed_entries
    assert "agent-ts/src/index.ts" in listed_entries


def test_pure_python_repo_does_not_flag_unrepresented_js_or_call_model(
    tmp_path: Path, monkeypatch
) -> None:
    source = _write_files(tmp_path / "repo", _langchain_python_files())
    output = tmp_path / "out"
    output.mkdir()

    ai_calls: list[int] = []

    async def _fake_ai(*args, **kwargs):
        ai_calls.append(1)
        return AiOutcome(
            kind="ok", pairs=(), refused=(), retryable=False, message="", complete=True
        )

    async def _fake_env_ai(src, rows, *, seconds, on_turn_end=None):
        return SimpleNamespace(required_by_entry={}, complete=True, forbidden=False)

    monkeypatch.setattr(agent_scan, "run_ai_step", _fake_ai)
    monkeypatch.setattr(agent_scan, "classify_required_envs", _fake_env_ai)

    exit_code = asyncio.run(agent_scan._work(_hosted_job(), source, output))
    assert exit_code == 0
    assert ai_calls == []


def test_python_agent_with_utility_js_without_llm_signals_stays_unaffected(
    tmp_path: Path,
) -> None:
    _write_files(
        tmp_path,
        {
            **_langchain_python_files(),
            "web/package.json": '{"name": "web", "dependencies": {"lodash": "^4.0.0"}}\n',
            "web/src/helper.ts": (
                "export function formatLabel(name: string): string {\n"
                "  return name.trim().toUpperCase();\n"
                "}\n"
            ),
        },
    )

    walk = walk_repo(tmp_path, deadline=time.monotonic() + 30.0)
    assert [c.entry for c in walk.agents] == ["ingest/pipeline.py"]
    assert walk.unrepresented_js_agent_project is False


def test_python_agent_with_side_folder_ts_agent_stays_unaffected(
    tmp_path: Path,
) -> None:
    _write_files(
        tmp_path,
        {
            **_langchain_python_files(),
            "examples/demo-ts/package.json": (
                '{"name": "demo-ts", "dependencies": {"openai": "^4.0.0"}}\n'
            ),
            "examples/demo-ts/index.ts": (
                'import OpenAI from "openai";\n'
                "const client = new OpenAI();\n"
                'export async function demo() { return client.chat.completions.create({ model: "gpt-4o", messages: [] }); }\n'
            ),
        },
    )

    walk = walk_repo(tmp_path, deadline=time.monotonic() + 30.0)
    assert walk.unrepresented_js_agent_project is False
