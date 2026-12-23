from __future__ import annotations

import json
from pathlib import Path

import pytest

from fi.alk.harness.scan_entry import (
    _SCRIPT_SERVES,
    ENTRY_OPTIONS_KEPT,
    Budget,
    _script_code,
    entry_options,
    start_file,
)

FOREVER = float("inf")
SERVER = (
    "import express from 'express';\n"
    "const app = express();\n"
    "app.get('/health', (_req, res) => res.send('ok'));\n"
    "app.post('/v1/chat/completions', (_req, res) => res.json({}));\n"
    "app.listen(process.env.PORT);\n"
)
BATCH = (
    "import { readdirSync, writeFileSync } from 'node:fs';\n"
    "for (const name of readdirSync('data')) writeFileSync(`out/${name}`, name);\n"
    "process.exit(0);\n"
)
AGENT = "import Anthropic from '@anthropic-ai/sdk';\nexport const client = new Anthropic();\n"
PACKAGE = json.dumps(
    {
        "type": "module",
        "scripts": {"start": "node src/server.ts", "batch": "node src/main.ts"},
        "dependencies": {"@anthropic-ai/sdk": "^0.40.0", "express": "^4.19.0"},
    }
)
ROUTES = (
    "from fastapi import FastAPI\n"
    "app = FastAPI()\n"
    "@app.get('/x')\n"
    "def x():\n"
    "    return 1\n"
)
DOCKERFILE = 'FROM node:22-slim\nWORKDIR /app\nCOPY . .\nCMD ["node","src/server.ts"]\n'


def _write(folder: Path, files: dict[str, str]) -> Path:
    for relative, content in files.items():
        path = folder / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return folder


def _agent(
    folder: Path,
    *,
    dockerfile: str | None = DOCKERFILE,
    package: str | None = PACKAGE,
    extra: dict[str, str] | None = None,
) -> Path:
    files = {"src/agent.ts": AGENT, "src/main.ts": BATCH, "src/server.ts": SERVER}
    if dockerfile is not None:
        files["Dockerfile"] = dockerfile
    if package is not None:
        files["package.json"] = package
    return _write(folder, {**files, **(extra or {})})


def test_the_dockerfile_cmd_names_the_server_over_the_batch_runner(
    tmp_path: Path,
) -> None:
    source = _agent(tmp_path, package=None)

    assert start_file(source, "") == "src/server.ts"


def test_the_start_script_names_the_entry_without_a_dockerfile(tmp_path: Path) -> None:
    source = _agent(tmp_path, dockerfile=None)

    assert start_file(source, "") == "src/server.ts"


@pytest.mark.parametrize(
    ("dockerfile", "with_package", "expected"),
    [
        ("FROM node:22\nCMD node src/main.ts | tee run.log\n", True, "src/server.ts"),
        ('FROM node:22\nCMD ["node", \n', True, "src/server.ts"),
        ('FROM node:22\nCMD ["node", "dist/server.js"]\n', True, "src/server.ts"),
        ('FROM node:22\nENTRYPOINT ["./start.sh"]\n', True, "src/server.ts"),
        ("FROM node:22\nCMD node src/main.ts | tee run.log\n", False, None),
        ('FROM node:22\nCMD ["node", "../outside.ts"]\n', False, None),
        ('FROM node:22\nCMD ["node", "/etc/server.ts"]\n', False, None),
        ("FROM node:22\nCMD node src/main.ts\n", False, "src/main.ts"),
        (
            'FROM node:22\nWORKDIR /app\nCMD ["sh", "-c", "exec node /app/src/main.ts"]\n',
            False,
            "src/main.ts",
        ),
        (
            'FROM node:22\nENTRYPOINT ["node"]\nCMD ["src/main.ts"]\n',
            False,
            "src/main.ts",
        ),
        ('FROM node:22\nCMD ["npm", "run", "batch"]\n', True, "src/main.ts"),
    ],
)
def test_a_dockerfile_it_cannot_use_falls_back_quietly(
    tmp_path: Path, dockerfile: str, with_package: bool, expected: str | None
) -> None:
    source = _agent(
        tmp_path, dockerfile=dockerfile, package=PACKAGE if with_package else None
    )

    assert start_file(source, "") == expected


def test_a_start_file_outside_the_folder_or_through_a_link_is_never_named(
    tmp_path: Path,
) -> None:
    outside = _write(tmp_path / "outside", {"server.ts": SERVER})
    source = _write(
        tmp_path / "source",
        {"agents/a/Dockerfile": 'FROM node:22\nCMD ["node", "linked/server.ts"]\n'},
    )
    (source / "agents/a/linked").symlink_to(outside, target_is_directory=True)

    assert start_file(source, "agents/a") is None


def test_a_python_dockerfile_cmd_with_dash_m_names_the_module_file(tmp_path: Path) -> None:
    source = _write(
        tmp_path,
        {
            "agent/__init__.py": "",
            "agent/graph.py": "from .tools import t\n",
            "agent/tools.py": "t = 1\n",
            "agent/server.py": "from .graph import t\n",
            "Dockerfile": 'FROM python:3.12\nCMD ["python", "-m", "agent.server"]\n',
        },
    )

    assert start_file(source, "") == "agent/server.py"


@pytest.mark.parametrize(
    ("dockerfile", "expected"),
    [
        ('FROM python:3.12\nCMD ["python3", "-u", "-m", "agent.server", "--port", "8080"]\n', "agent/server.py"),
        ('FROM python:3.12\nCMD ["python3", "-magent.server"]\n', "agent/server.py"),
        ('FROM python:3.12\nCMD ["uv", "run", "--no-sync", "python", "-m", "agent.server"]\n', "agent/server.py"),
        ('FROM python:3.12\nCMD ["python", "-m", "agent"]\n', "agent/__main__.py"),
        ('FROM python:3.12\nCMD ["python", "-m", "agent.missing"]\n', None),
        ('FROM python:3.12\nCMD ["python", "-c", "import agent.server"]\n', None),
        ('FROM python:3.12\nCMD ["python", "-m", "../outside"]\n', None),
    ],
)
def test_a_python_module_start_command_resolves_only_valid_in_repo_modules(
    tmp_path: Path, dockerfile: str, expected: str | None
) -> None:
    source = _write(
        tmp_path,
        {
            "agent/__init__.py": "",
            "agent/__main__.py": "print('main')\n",
            "agent/server.py": "print('server')\n",
            "Dockerfile": dockerfile,
        },
    )

    assert start_file(source, "") == expected


def test_a_python_procfile_web_line_names_the_entry(tmp_path: Path) -> None:
    source = _write(
        tmp_path,
        {
            "Procfile": "worker: python main.py\nweb: python app.py\n",
            "app.py": "",
            "main.py": "",
        },
    )

    assert start_file(source, "") == "app.py"


def test_entry_options_put_the_entry_first_and_say_why_each_is_listed(
    tmp_path: Path,
) -> None:
    source = _agent(
        tmp_path,
        extra={"tests/server.test.ts": SERVER, "node_modules/x/index.js": SERVER},
    )

    options = entry_options(
        source,
        "",
        "src/server.ts",
        picked="src/main.ts",
        started="src/server.ts",
        budget=Budget(),
        deadline=FOREVER,
    )

    assert options == (
        ("src/server.ts", "start_command"),
        ("src/main.ts", "picked"),
        ("src/agent.ts", "runnable"),
    )


def test_entry_options_list_serving_files_before_other_code(tmp_path: Path) -> None:
    source = _agent(
        tmp_path,
        dockerfile=None,
        package=None,
        extra={
            "api/routes.py": ROUTES,
            **{f"lib/tool_{index}.ts": "export const x = 1;\n" for index in range(12)},
        },
    )

    options = entry_options(
        source,
        "",
        "src/main.ts",
        picked="src/main.ts",
        started=None,
        budget=Budget(),
        deadline=FOREVER,
    )

    assert options[:3] == (
        ("src/main.ts", "picked"),
        ("api/routes.py", "serves"),
        ("src/server.ts", "serves"),
    )
    assert len(options) == ENTRY_OPTIONS_KEPT
    assert {reason for _, reason in options[3:]} == {"runnable"}


def test_entry_options_stop_at_their_budget(tmp_path: Path) -> None:
    source = _agent(tmp_path)

    options = entry_options(
        source,
        "",
        "src/main.ts",
        picked="src/main.ts",
        started=None,
        budget=Budget(files=0),
        deadline=FOREVER,
    )

    assert options == (("src/main.ts", "picked"),)


@pytest.mark.parametrize(
    ("line", "serves"),
    [
        ("app.listen(process.env.PORT);", True),
        ("server.listen(port, () => console.log('up'));", True),
        ("http.createServer(handler);", True),
        ("Bun.serve({ fetch });", True),
        ("Deno.serve(handler);", True),
        ("const app = new Hono();", True),
        ("const app = fastify({ logger: true });", True),
        ("const app = express();", True),
        ("// app.listen(3000);", False),
        ("/* server.listen(3000); */", False),
        ("console.log('call app.listen(3000) to start');", False),
        ("const listenTo = 1;", False),
        ("emitter.listener(1);", False),
        ("import express from 'express';", False),
    ],
)
def test_a_script_serves_only_when_its_code_listens(line: str, serves: bool) -> None:
    assert (_SCRIPT_SERVES.search(_script_code(line)) is not None) is serves
