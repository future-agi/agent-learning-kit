from __future__ import annotations

import ast
import gc
import inspect
import io
import itertools
import json
import os
import random
import subprocess
import sys
import time
import tokenize
import tracemalloc
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from fi.alk.harness import framework_detection as fd
from fi.alk.harness import scan_walk, source_folder
from fi.alk.harness.scan_walk import (
    Candidate,
    WalkResult,
    build_hazard,
    describe_entry,
    fits_path_rule,
    walk_repo,
)

GRAPH = "from langgraph.graph import StateGraph\nStateGraph(dict)\n"
CLIENT = "from openai import OpenAI\nOpenAI()\n"
# Given its key, a client reads none for itself, so it adds no name to its row.
KEYED_CLIENT = "from openai import OpenAI\nOpenAI(api_key=key)\n"
FOREVER = float("inf")
ALLOWANCE = 1_000_000_000


def _write(folder: Path, files: dict[str, str]) -> None:
    for relative, content in files.items():
        path = folder / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


def _walk(source: Path, **kwargs: object) -> WalkResult:
    return walk_repo(source, deadline=FOREVER, **kwargs)  # type: ignore[arg-type]


def _entries(result: WalkResult) -> list[str]:
    return [agent.entry for agent in result.agents]


def _agent(result: WalkResult, entry: str) -> Candidate:
    return next(agent for agent in result.agents if agent.entry == entry)


def _snapshot(folder: Path) -> list[tuple[str, int, int]]:
    seen = []
    for directory, directories, files in os.walk(folder, followlinks=False):
        for name in sorted(directories + files):
            path = os.path.join(directory, name)
            status = os.lstat(path)
            seen.append((path, status.st_size, status.st_mtime_ns))
    return sorted(seen)


def _token_work(source: str) -> int:
    tokens = tokenize.tokenize(io.BytesIO(source.encode()).readline)
    return sum(len(token.line) for token in tokens)


def test_the_walk_skips_what_the_build_skips_and_never_follows_a_link(
    tmp_path: Path,
) -> None:
    outside = tmp_path / "outside"
    _write(outside, {"agent_graph.py": GRAPH})
    source = tmp_path / "source"
    ran = tmp_path / "ran"
    _write(
        source,
        {
            "app/graph.py": GRAPH + f"open({str(ran)!r}, 'w').close()\n",
            "app/build/graph.py": GRAPH,
            "build/graph.py": GRAPH,
            "env/graph.py": GRAPH,
            "node_modules/pkg/graph.py": GRAPH,
            ".venv/lib/graph.py": GRAPH,
            "lib/site-packages/graph.py": GRAPH,
            "lib/site/pkg-1.0.dist-info/METADATA": "Name: pkg\n",
            "lib/site/graph.py": GRAPH,
        },
    )
    (source / "linked").symlink_to(outside, target_is_directory=True)
    (source / "linked_graph.py").symlink_to(outside / "agent_graph.py")
    before = _snapshot(tmp_path)

    result = _walk(source)

    assert sorted(_entries(result)) == ["app/build/graph.py", "app/graph.py"]
    assert result.unread_files == 1
    assert result.stopped == ""
    assert not ran.exists()
    assert _snapshot(tmp_path) == before


def test_a_heavy_file_uses_only_its_own_allowance(tmp_path: Path) -> None:
    # Every mention of `C`, in its imports and its uses, walks all of its targets.
    targets = 500
    imports = "".join(f"import crewai.m{index} as C\n" for index in range(targets))
    light = imports + "C.Crew()\n" * 100
    heavy = imports + "C.Crew()\n" * 1_500
    per_mention = fd._WORK_PER_TARGET * targets
    light_work = (targets + 100) * per_mention + 3 * _token_work(light)
    heavy_work = (targets + 1_500) * per_mention
    assert scan_walk._FILE_WORK == ALLOWANCE
    assert light_work < ALLOWANCE < 2 * light_work
    assert ALLOWANCE < heavy_work < fd._MAX_WORK
    _write(tmp_path, {"a_light.py": light, "b_light.py": light, "c_heavy.py": heavy})

    result = _walk(tmp_path)

    assert _entries(result) == ["a_light.py", "b_light.py"]
    assert result.unread_files == 1
    assert result.stopped == ""


def test_the_private_detector_names_it_uses_exist() -> None:
    for name in (
        "_ALWAYS_SKIPPED",
        "_TOP_ONLY_SKIPS",
        "_FileScan",
        "_has_long_line",
        "_is_side_file",
        "_is_side_part",
        "_OverBudget",
        "_own_modules",
        "_read_file",
        "_scan_file",
        "_visible_tokens",
    ):
        assert hasattr(fd, name), name
    assert hasattr(source_folder, "_FOLDER_FORM")
    assert source_folder._FOLDER_MAX == 512
    assert list(inspect.signature(fd._FileScan).parameters) == [
        "shadowed",
        "outside_names",
        "work",
    ]
    assert "read_uses" in inspect.signature(fd._scan_file).parameters


@pytest.mark.parametrize(
    "shape",
    [
        b'x = """never closed\n',
        b"if True:\n        a = 1\n    b = 2\n",
        b"if True:\n\ta = 1\n        b = 2\n",
        b"# caf\xe9\nx = 1\n",
        b"x = 1\x00\n",
    ],
    ids=["unclosed_string", "bad_dedent", "tab_and_spaces", "latin1_no_coding", "null"],
)
def test_a_file_the_tokenizer_rejects_is_unread_not_a_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shape: bytes
) -> None:
    (tmp_path / "a_shape.py").write_bytes(GRAPH.encode() + shape)
    _write(tmp_path, {"z_agent.py": GRAPH})

    result = _walk(tmp_path)

    assert result.stopped == ""
    assert "z_agent.py" in _entries(result)
    assert ("a_shape.py" in _entries(result)) != (result.unread_files == 1)

    def rejects(data: bytes, work: object, **options: object) -> object:
        raise LookupError("a reader fault of any kind")

    monkeypatch.setattr(scan_walk, "_visible_tokens", rejects)
    failing = _walk(tmp_path)

    assert failing.stopped == ""
    assert failing.agents == ()
    assert failing.unread_files == 2


def test_the_token_pass_writes_no_warnings(
    tmp_path: Path, capfd: pytest.CaptureFixture[str], recwarn: pytest.WarningsRecorder
) -> None:
    _write(
        tmp_path,
        {"agent.py": CLIENT + ("import os\nos.getenv('A\\{')\nx = f'\\{a}'\n" * 3)},
    )

    _walk(tmp_path)

    assert not recwarn.list
    assert "Warning" not in capfd.readouterr().err


@pytest.mark.parametrize("entry", ["app/agent.py", "examples/demo/agent.py"])
def test_a_fixture_runner_is_not_another_agent(tmp_path: Path, entry: str) -> None:
    _write(
        tmp_path,
        {
            entry: "from google.adk.agents import Agent\nroot_agent = Agent(name='demo')\n",
            "tests/test_runner.py": (
                "from google.adk.runners import InMemoryRunner as Runner\n"
                "def test_run(agent):\n"
                "    runner = Runner(agent=agent)\n"
            ),
        },
    )

    assert _entries(_walk(tmp_path)) == [entry]


def test_a_relative_import_joins_the_sub_agent(tmp_path: Path) -> None:
    _write(
        tmp_path,
        {
            "app/__init__.py": "",
            "app/main.py": GRAPH
            + "from . import planner\n"
            + "def build():\n    from .researcher import agent\n    return agent\n",
            "app/planner.py": GRAPH,
            "app/researcher.py": GRAPH,
            "deep/a/b/main.py": GRAPH
            + "from ..helpers import util\nfrom .. import (shared)\n",
            "deep/a/helpers/util.py": GRAPH,
            "deep/a/shared.py": GRAPH,
            "pkg/pyproject.toml": "",
            "pkg/run.py": GRAPH + "import tools.search\n",
            "pkg/src/tools/search.py": GRAPH,
        },
    )

    result = _walk(tmp_path)

    assert sorted(_entries(result)) == ["app/main.py", "deep/a/b/main.py", "pkg/run.py"]


LIVEKIT_ENTRY = (
    "from livekit.agents import AgentSession, cli\n"
    "from ride.booking import RideAgent\n"
    "session = AgentSession()\n"
    "cli.run_app(None)\n"
)
LIVEKIT_AGENT_CLASS = "from livekit.agents import Agent\nclass RideAgent(Agent):\n    pass\n"


def test_a_pyproject_that_does_not_parse_is_not_an_unread_file(tmp_path: Path) -> None:
    _write(tmp_path, {"pyproject.toml": "[tool.setuptools\npackage-dir = {", "bot.py": CLIENT})

    result = _walk(tmp_path)

    assert _entries(result) == ["bot.py"]
    assert result.unread_files == 0
    assert result.stopped == ""


def test_macos_metadata_files_in_an_upload_are_not_unread(tmp_path: Path) -> None:
    _write(tmp_path, {"agent/graph.py": GRAPH})
    (tmp_path / "agent" / "._graph.py").write_bytes(
        b"\x00\x05\x16\x07\x00\x02\x00\x00\xff\xfe"
    )

    result = _walk(tmp_path, upload=True)

    assert _entries(result) == ["agent/graph.py"]
    assert result.unread_files == 0


def test_a_dot_underscore_python_file_without_the_metadata_header_is_still_read(
    tmp_path: Path,
) -> None:
    (tmp_path / "._graph.py").write_bytes(b"\xff\xfe not python")
    _write(tmp_path, {"graph.py": GRAPH})

    result = _walk(tmp_path)

    assert result.unread_files == 1


def test_a_package_dir_outside_its_project_is_not_followed(tmp_path: Path) -> None:
    _write(
        tmp_path,
        {
            "svc/pyproject.toml": '[tool.setuptools]\npackage-dir = {ride = "../shared"}\n',
            "svc/agent.py": LIVEKIT_ENTRY,
            "shared/booking.py": LIVEKIT_AGENT_CLASS,
        },
    )

    assert sorted(_entries(_walk(tmp_path))) == ["shared/booking.py", "svc/agent.py"]


def test_an_import_through_a_setuptools_package_dir_joins_its_agent(tmp_path: Path) -> None:
    _write(
        tmp_path,
        {
            "pyproject.toml": (
                '[tool.setuptools]\npackages = ["ride"]\npackage-dir = {ride = "agent"}\n'
            ),
            "agent/__init__.py": "",
            "agent/agent.py": LIVEKIT_ENTRY,
            "agent/booking.py": LIVEKIT_AGENT_CLASS,
        },
    )

    result = _walk(tmp_path)

    assert _entries(result) == ["agent/agent.py"]
    assert result.unread_files == 0


def test_a_root_package_dir_is_an_import_root(tmp_path: Path) -> None:
    _write(
        tmp_path,
        {
            "pyproject.toml": '[tool.setuptools.package-dir]\n"" = "lib"\n',
            "run.py": LIVEKIT_ENTRY,
            "lib/ride/booking.py": LIVEKIT_AGENT_CLASS,
        },
    )

    assert _entries(_walk(tmp_path)) == ["run.py"]


def test_an_adk_runner_using_an_agent_fixture_is_not_an_agent(tmp_path: Path) -> None:
    agent = "from google.adk.agents import Agent\nroot_agent = Agent(name='shop')\n"
    runner = (
        "from google.adk.runners import InMemoryRunner as Run\n"
        "def test_run(root_agent):\n"
        "    return Run(agent=root_agent)\n"
    )
    _write(tmp_path, {"app/agent.py": agent, "tests/test_runner.py": runner})
    assert _entries(_walk(tmp_path)) == ["app/agent.py"]

    # Real agent definitions outside test paths (including examples) remain discoverable,
    # while test files stay excluded from runnable agent candidates.
    _write(tmp_path, {"examples/demo.py": agent, "tests/test_agent.py": runner + agent})
    assert sorted(_entries(_walk(tmp_path))) == [
        "app/agent.py",
        "examples/demo.py",
    ]


def test_settings_tools_and_clients_are_read(tmp_path: Path) -> None:
    source = tmp_path / "one"
    _write(
        source,
        {
            "bot.py": "import os\n"
            + CLIENT
            + "a = os.getenv('FIRST')\n"
            + 'b = os.environ.get("SECOND")\n'
            + "c = os.environ['THIRD']\n"
            + "d = os.getenv(f'FOURTH')\n"
            + "e = os.getenv('FIF' 'TH')\n"
            + "f = os.getenv('SIX' + 'TH')\n"
            + "g = os.getenv(NAME)\n"
            + "h = os.environ[b'EIGHTH']\n"
            + "def handler():\n    return os.getenv(  'NINTH'  )\n"
            + "@tool\ndef one(): ...\n"
            + "@function_tool\ndef two(): ...\n"
            + "@mcp.tool()\ndef three(): ...\n"
            + "@agents.function_tool(name='x')\ndef four(): ...\n"
            + "@toolkit\ndef not_a_tool(): ...\n"
        },
    )

    [agent] = _walk(source).agents

    assert agent.sign == "client"
    # The code's names, then the key `OpenAI()` reads for itself.
    assert agent.env_names == ("FIRST", "NINTH", "SECOND", "THIRD", "OPENAI_API_KEY")
    assert agent.tools == 4
    assert [(kind, path) for kind, path, _ in agent.evidence] == [
        ("client openai", "bot.py")
    ]

    forms = {
        "openai.py": "OpenAI()",
        "openai_async.py": "AsyncOpenAI()",
        "openai_azure.py": "openai.AzureOpenAI()",
        "anthropic.py": "Anthropic()",
        "anthropic_async.py": "AsyncAnthropic()",
        "genai.py": "genai.Client()",
        "mistral.py": "Mistral(api_key=k)",
        "cohere.py": "cohere.Client()",
        "cohere_v2.py": "cohere.ClientV2()",
        "groq.py": "Groq()",
        "litellm.py": "litellm.completion(model=m)",
        "litellm_async.py": "litellm.acompletion(model=m)",
    }
    clients = tmp_path / "clients"
    _write(clients, {name: call + "\n" for name, call in forms.items()})
    _write(clients, {"not_a_client.py": "other.Client()\nOpenAI\n"})

    assert sorted(_entries(_walk(clients))) == sorted(forms)


def test_a_getenv_default_is_never_an_env_name(tmp_path: Path) -> None:
    _write(
        tmp_path,
        {
            "bot.py": "import os\n"
            + CLIENT
            + "key = os.getenv('API_KEY', 'sk-fake-123')\n"
            + "url = os.getenv('BASE_URL', 'FALLBACK_NAME')\n"
            + "region = os.environ.get('REGION', 'DEFAULT_REGION')\n"
            + "model = os.getenv('MODEL', default='DEFAULT_MODEL')\n"
        },
    )

    [agent] = _walk(tmp_path).agents

    assert agent.env_names == (
        "API_KEY",
        "BASE_URL",
        "MODEL",
        "REGION",
        "OPENAI_API_KEY",
    )
    assert "sk-fake-123" not in repr(agent)


def test_env_files_with_values_are_never_opened(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(
        tmp_path,
        {
            ".env": "GROQ_API_KEY=sk-fake-123\n",
            ".env.local": "LOCAL_SECRET=sk-fake-456\n",
            "app/.env": "APP_SECRET=sk-fake-789\n",
            ".env.example": "# a note\nOPENAI_API_KEY=sk-fake-000\n"
            "export ANTHROPIC_API_KEY=1\n BAD-NAME=2\n",
            "bot.py": CLIENT,
        },
    )
    opened: list[str] = []
    read = scan_walk._read_file

    def spy(path: str, limit: int) -> bytes:
        opened.append(os.path.basename(path))
        return read(path, limit)

    monkeypatch.setattr(scan_walk, "_read_file", spy)

    result = _walk(tmp_path)

    assert ".env.example" in opened
    assert ".env" not in opened
    assert ".env.local" not in opened
    [agent] = result.agents
    # `GROQ_API_KEY` is an SDK name only `.env` holds: its absence shows `.env` stays unread.
    assert agent.env_names == ("ANTHROPIC_API_KEY", "OPENAI_API_KEY")
    assert "sk-fake" not in repr(result)


@pytest.mark.parametrize(
    "content",
    [b"{not json", b"[" * 100_000 + b"]" * 100_000, b'{"graphs": "\xff"}'],
    ids=["not_json", "deep", "not_utf8"],
)
def test_a_broken_langgraph_json_is_unread_not_a_crash(
    tmp_path: Path, content: bytes
) -> None:
    (tmp_path / "langgraph.json").write_bytes(content)
    _write(tmp_path, {"graph.py": GRAPH})

    result = _walk(tmp_path)

    assert result.stopped == ""
    assert result.unread_files == 1
    assert _entries(result) == ["graph.py"]


def test_the_walk_limit_and_the_clock_stop_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert (scan_walk._MAX_JOINED, scan_walk._MAX_BYTES, scan_walk._MAX_HELD) == (
        40_000,
        268_435_456,
        1_610_612_736,
    )
    _write(tmp_path, {"a.py": GRAPH, "b.py": GRAPH, "c.py": GRAPH})
    calls: list[int] = []

    def clock() -> float:
        calls.append(1)
        return 0.0 if len(calls) == 1 else 100.0

    timed = walk_repo(tmp_path, deadline=10.0, clock=clock)

    assert timed.stopped == "clock"
    assert _entries(timed) == ["a.py"]
    # The walk checked before each of its two files; the join after it checks the clock too.
    assert len(calls) >= 2

    monkeypatch.setattr(scan_walk, "_MAX_JOINED", 2)
    by_count = _walk(tmp_path)
    assert by_count.stopped == "limit"
    assert _entries(by_count) == ["a.py", "b.py"]

    monkeypatch.setattr(scan_walk, "_MAX_JOINED", 40_000)
    monkeypatch.setattr(scan_walk, "_MAX_BYTES", len(GRAPH))
    by_bytes = _walk(tmp_path)
    assert by_bytes.stopped == "limit"
    assert _entries(by_bytes) == ["a.py"]


def test_a_memory_error_stops_the_walk_with_its_facts_dropped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(tmp_path, {"a.py": GRAPH, "b.py": GRAPH})
    walks: list[scan_walk._Walk] = []

    class Recording(scan_walk._Walk):
        def __init__(self, *args: object, **kwargs: object) -> None:
            super().__init__(*args, **kwargs)  # type: ignore[arg-type]
            walks.append(self)

    read = scan_walk._read_file

    def runs_out(path: str, limit: int) -> bytes:
        if path.endswith("b.py"):
            raise MemoryError()
        return read(path, limit)

    monkeypatch.setattr(scan_walk, "_Walk", Recording)
    monkeypatch.setattr(scan_walk, "_read_file", runs_out)

    result = _walk(tmp_path)

    assert result.stopped == "memory"
    assert result.agents == ()
    [walk] = walks
    assert walk.facts == {}


def test_a_weak_candidate_does_not_swallow_a_strong_one(tmp_path: Path) -> None:
    _write(
        tmp_path,
        {
            "app/pyproject.toml": "",
            "app/graph.py": GRAPH + "from llm import ask\n",
            "app/llm.py": CLIENT,
            "reporter/pyproject.toml": "",
            "reporter/run.py": CLIENT + "from app.graph import graph\n",
        },
    )

    result = _walk(tmp_path)

    assert sorted(_entries(result)) == ["app/graph.py", "reporter/run.py"]


def test_a_side_folder_script_does_not_swallow_the_agent(tmp_path: Path) -> None:
    _write(
        tmp_path,
        {
            "app/graph.py": GRAPH,
            "examples/run.py": GRAPH + "from app.graph import graph\n",
        },
    )

    result = _walk(tmp_path)

    assert [(agent.entry, agent.side) for agent in result.agents] == [
        ("app/graph.py", False),
        ("examples/run.py", True),
    ]
    assert result.candidate_outside_side


def test_an_import_cycle_is_one_agent(tmp_path: Path) -> None:
    direct = tmp_path / "direct"
    _write(
        direct,
        {"long_name.py": GRAPH + "import b\n", "b.py": GRAPH + "import long_name\n"},
    )
    through = tmp_path / "through"
    _write(
        through,
        {
            "c2.py": GRAPH + "import c1\n",
            "c1.py": GRAPH + "import helper\n",
            "helper.py": "import c2\n",
        },
    )

    assert _entries(_walk(direct)) == ["b.py"]
    assert _entries(_walk(through)) == ["c1.py"]


def test_a_client_beside_a_stronger_agent_is_not_listed(tmp_path: Path) -> None:
    _write(
        tmp_path,
        {
            "pyproject.toml": "",
            "app/graph.py": GRAPH,
            "tools/backfill.py": CLIENT,
            "other/pyproject.toml": "",
            "other/bot.py": CLIENT,
        },
    )

    result = _walk(tmp_path)

    assert sorted(_entries(result)) == ["app/graph.py", "other/bot.py"]


def test_a_root_test_file_is_never_an_agent(tmp_path: Path) -> None:
    _write(
        tmp_path,
        {"test_agent.py": GRAPH, "agent_test.py": GRAPH, "conftest.py": GRAPH},
    )

    result = _walk(tmp_path)

    assert result.agents == ()
    assert not result.candidate_outside_side
    assert not result.source_outside_side


def test_the_project_folder_rule(tmp_path: Path) -> None:
    one = tmp_path / "one"
    _write(
        one,
        {"pyproject.toml": "", "app/graph.py": GRAPH, "examples/run.py": GRAPH},
    )
    two = tmp_path / "two"
    _write(
        two,
        {
            "svc/pyproject.toml": "",
            "svc/a/x.py": GRAPH,
            "svc/b/y.py": GRAPH,
            "lone/requirements.txt": "",
            "lone/deep/z.py": GRAPH,
            "plain/graph.py": GRAPH,
        },
    )

    first = _walk(one)
    second = _walk(two)

    assert {agent.entry: agent.subfolder for agent in first.agents} == {
        "app/graph.py": "",
        "examples/run.py": "examples",
    }
    assert ("project pyproject.toml", "pyproject.toml", 0) in _agent(
        first, "app/graph.py"
    ).evidence
    assert {agent.entry: agent.subfolder for agent in second.agents} == {
        "svc/a/x.py": "svc/a",
        "svc/b/y.py": "svc/b",
        "lone/deep/z.py": "lone",
        "plain/graph.py": "plain",
    }


def test_two_graphs_in_one_langgraph_json_mark_the_folder(tmp_path: Path) -> None:
    _write(
        tmp_path,
        {
            "svc/pyproject.toml": "",
            "svc/langgraph.json": json.dumps(
                {"graphs": {"a": "./a.py:graph", "b": "./b.py:graph"}}
            ),
            "svc/a.py": "graph = None\n",
            "svc/b.py": "graph = None\n",
            "one/langgraph.json": json.dumps({"graphs": {"a": "./a.py:graph"}}),
            "one/a.py": "graph = None\n",
        },
    )

    result = _walk(tmp_path)

    assert [
        (agent.entry, agent.sign, agent.subfolder, agent.build_may_stop)
        for agent in result.agents
    ] == [
        ("one/a.py", "graph", "one", ""),
        ("svc/a.py", "graph", "svc", "graphs"),
        ("svc/b.py", "graph", "svc", "graphs"),
    ]
    assert ("graph", "svc/langgraph.json", 0) in _agent(result, "svc/a.py").evidence
    assert build_hazard(tmp_path, "svc") == "graphs"
    assert build_hazard(tmp_path, "one") == ""


def test_two_agent_py_files_mark_the_folder(tmp_path: Path) -> None:
    _write(
        tmp_path,
        {
            "bot/requirements.txt": "",
            "bot/agent.py": CLIENT,
            "bot/tests/agent.py": "x = 1\n",
            "single/agent.py": CLIENT,
            "single/node_modules/pkg/agent.py": "",
            "single/.venv/agent.py": "",
            "single/__pycache__/agent.py": "",
            "kept/agent.py": "",
            "kept/venv/agent.py": "",
        },
    )

    result = _walk(tmp_path)

    assert {
        agent.entry: (agent.sign, agent.subfolder, agent.build_may_stop)
        for agent in result.agents
    } == {
        "bot/agent.py": ("agent_py", "bot", "agent_py"),
        "single/agent.py": ("agent_py", "single", ""),
    }
    assert build_hazard(tmp_path, "kept") == "agent_py"


def test_more_than_fifty_agents_in_one_folder_keeps_fifty(tmp_path: Path) -> None:
    _write(tmp_path, {f"bot_{index:02d}.py": CLIENT for index in range(51)})

    over = _walk(tmp_path)

    assert _entries(over) == [f"bot_{index:02d}.py" for index in range(50)]
    assert over.more_than_fifty

    (tmp_path / "bot_50.py").unlink()
    exact = _walk(tmp_path)

    assert len(exact.agents) == 50
    assert not exact.more_than_fifty


def test_paths_the_path_rule_rejects_are_left_out(tmp_path: Path) -> None:
    long_folder = "/".join(["d" * 100] * 5)
    _write(
        tmp_path,
        {
            "main.py": GRAPH,
            "ok/graph.py": GRAPH,
            "my agent/graph.py": GRAPH,
            "svc\n/graph.py": GRAPH,
            f"{long_folder}/graph.py": GRAPH,
        },
    )

    result = _walk(tmp_path)

    assert {agent.entry: agent.subfolder for agent in result.agents} == {
        "main.py": "",
        "ok/graph.py": "ok",
    }
    assert result.paths_left_out == 3
    assert fits_path_rule("ok/graph.py")
    assert fits_path_rule("x" * 512)
    assert not fits_path_rule("")
    assert not fits_path_rule("svc\n")
    assert not fits_path_rule("a/../b")
    assert not fits_path_rule("x" * 513)


def test_an_upload_keeps_one_agent_at_the_root_counted_for_the_root(
    tmp_path: Path,
) -> None:
    source = tmp_path / "repo"
    _write(
        source,
        {
            "svc/pyproject.toml": "",
            "svc/graph.py": GRAPH + "import os\nos.getenv('SVC_KEY')\n",
            "main.py": "import os\nos.getenv('ROOT_KEY')\n@tool\ndef search(): ...\n",
            "prompts/system.txt": "hello\n",
            ".env.example": "OPENAI_API_KEY=x\n",
            "tests/test_x.py": "import os\nos.getenv('TEST_KEY')\n",
            "other/bot.py": CLIENT,
        },
    )

    uploaded = _walk(source, upload=True)
    listed = _walk(source)

    [agent] = uploaded.agents
    assert (agent.entry, agent.subfolder) == ("svc/graph.py", "")
    assert agent.env_names == ("ROOT_KEY", "SVC_KEY", "OPENAI_API_KEY")
    assert agent.tools == 1
    assert agent.prompt_files == 1
    assert agent.build_may_stop == build_hazard(source, "")
    assert uploaded.upload_others == 1
    in_folder = _agent(listed, "svc/graph.py")
    assert in_folder.subfolder == "svc"
    assert in_folder.env_names == ("SVC_KEY", "OPENAI_API_KEY")
    assert (in_folder.tools, in_folder.prompt_files) == (0, 0)

    side_only = tmp_path / "side"
    _write(
        side_only,
        {
            "examples/run.py": CLIENT + "import os\nos.getenv('SIDE_KEY')\n",
            "main.py": "import os\nos.getenv('MAIN_KEY')\n",
        },
    )

    [side] = _walk(side_only, upload=True).agents

    assert (side.entry, side.subfolder, side.side) == ("examples/run.py", "", True)
    assert side.env_names == ("MAIN_KEY", "SIDE_KEY", "OPENAI_API_KEY")


def test_env_names_are_checked_and_ordered(tmp_path: Path) -> None:
    names = [
        "Z_CODE",
        "A_CODE",
        "BAD NAME",
        "ENDS\\n",
        "1DIGIT",
        "X" * 129,
        "Y" * 128,
        "A_CODE",
        "naïve",
        "OPENAI_API_KEY",
    ]
    code = "import os\n" + CLIENT + "".join(f"os.getenv('{n}')\n" for n in names)
    _write(
        tmp_path,
        {
            "svc/pyproject.toml": "",
            "svc/bot.py": code,
            "svc/.env.example": "GROQ_API_KEY=1\nexport ANTHROPIC_API_KEY=2\nOPENAI_API_KEY=3\n"
            "A_CODE=4\nB_TEMPLATE=5\n",
            "svc/.env.template": "CO_API_KEY=1\n",
            ".env.sample": "MISTRAL_API_KEY=1\n",
            "elsewhere/.env.template": "HF_TOKEN=1\n",
        },
    )

    [agent] = _walk(tmp_path).agents

    # The code's names first, each once, then the SDK names of the agent's folder's templates
    # and the root's, sorted; another folder's template adds nothing.
    assert agent.subfolder == "svc"
    assert agent.env_names == (
        "A_CODE",
        "OPENAI_API_KEY",
        "Y" * 128,
        "Z_CODE",
        "ANTHROPIC_API_KEY",
        "CO_API_KEY",
        "GROQ_API_KEY",
        "MISTRAL_API_KEY",
    )


def test_describe_entry_reads_process_env(tmp_path: Path) -> None:
    _write(
        tmp_path,
        {
            "web/package.json": "{}\n",
            "web/src/agent.ts": "const a = process.env.OPENAI_API_KEY;\n"
            'const b = process.env["OTHER_KEY"];\n'
            "const c = process.env['THIRD_KEY'];\n"
            "const d = process.env[name];\n"
            "const e = myprocess.env.NOT_THIS;\n",
            "web/src/util.mjs": "export const u = process.env.UTIL_KEY;\n",
            "web/tests/agent.test.ts": "process.env.TEST_ONLY;\n",
            "web/node_modules/pkg/index.js": "process.env.DEPENDENCY_KEY;\n",
            "web/.env.example": "GROQ_API_KEY=1\n",
            ".env.sample": "MISTRAL_API_KEY=1\n",
            "api/server.js": "process.env.ELSEWHERE;\n",
        },
    )

    candidate = describe_entry(tmp_path, "web/src/agent.ts", "web", deadline=FOREVER)

    assert candidate is not None
    assert (candidate.sign, candidate.subfolder, candidate.side, candidate.partial) == (
        "client",
        "web",
        False,
        False,
    )
    assert candidate.env_names == (
        "OPENAI_API_KEY",
        "OTHER_KEY",
        "THIRD_KEY",
        "UTIL_KEY",
        "GROQ_API_KEY",
        "MISTRAL_API_KEY",
    )


def test_describe_entry_keeps_the_models_folder_or_finds_package_json(
    tmp_path: Path,
) -> None:
    source = tmp_path / "repo"
    _write(
        source,
        {
            "pyproject.toml": "",
            "web/package.json": "{}\n",
            "web/src/agent.ts": "export {};\n",
            "plain/deep/bot.py": CLIENT,
        },
    )
    bare = tmp_path / "bare"
    _write(bare, {"a/b/bot.py": CLIENT})

    def folder_of(root: Path, entry: str, folder: str, upload: bool = False) -> str:
        found = describe_entry(root, entry, folder, deadline=FOREVER, upload=upload)
        assert found is not None
        return found.subfolder

    assert folder_of(source, "web/src/agent.ts", "web/src") == "web/src"
    assert folder_of(source, "web/src/agent.ts", "") == ""
    assert folder_of(source, "web/src/agent.ts", "elsewhere") == "web"
    assert folder_of(source, "web/src/agent.ts", "web/sr") == "web"
    assert folder_of(source, "web/src/agent.ts", "web\n") == "web"
    assert folder_of(source, "plain/deep/bot.py", "nowhere") == ""
    assert folder_of(source, "web/src/agent.ts", "web/src", upload=True) == ""
    assert folder_of(bare, "a/b/bot.py", "x") == "a/b"
    assert describe_entry(source, "web/src/agent.ts\n", "web", deadline=FOREVER) is None
    assert describe_entry(source, "", "", deadline=FOREVER) is None


def test_describe_entry_stops_at_its_deadline_with_partial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert (scan_walk._DESCRIBE_FILES, scan_walk._DESCRIBE_BYTES) == (2_000, 33_554_432)
    _write(
        tmp_path,
        {
            "web/package.json": "{}\n",
            "web/agent.ts": "process.env.FIRST;\n",
            "web/b.ts": "process.env.SECOND;\n",
            "web/c.ts": "process.env.THIRD;\n",
        },
    )

    late = describe_entry(
        tmp_path, "web/agent.ts", "web", deadline=0.0, clock=lambda: 1.0
    )
    on_time = describe_entry(
        tmp_path, "web/agent.ts", "web", deadline=10.0, clock=lambda: 1.0
    )
    monkeypatch.setattr(scan_walk, "_DESCRIBE_FILES", 1)
    capped = describe_entry(tmp_path, "web/agent.ts", "web", deadline=FOREVER)

    assert late is not None and on_time is not None and capped is not None
    assert (late.entry, late.partial, late.env_names) == ("web/agent.ts", True, ())
    assert not on_time.partial
    assert on_time.env_names == ("FIRST", "SECOND", "THIRD")
    assert (capped.partial, capped.env_names) == (True, ("FIRST",))


# The 48 SDK setting names, typed here rather than taken from `_SDK_SETTINGS`, so a change to
# either fails `test_the_sdk_names`: the only names a template adds to a row.
SDK_NAMES = frozenset(
    {
        "OPENAI_API_KEY",
        "OPENAI_BASE_URL",
        "OPENAI_ORG_ID",
        "OPENAI_PROJECT_ID",
        "OPENAI_API_VERSION",
        "AZURE_OPENAI_API_KEY",
        "AZURE_OPENAI_ENDPOINT",
        "AZURE_OPENAI_AD_TOKEN",
        "GOOGLE_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_GENERATIVE_AI_API_KEY",
        "GOOGLE_GENAI_USE_VERTEXAI",
        "GOOGLE_GENAI_USE_ENTERPRISE",
        "GOOGLE_GEMINI_BASE_URL",
        "GOOGLE_VERTEX_BASE_URL",
        "GOOGLE_CLOUD_PROJECT",
        "GOOGLE_CLOUD_LOCATION",
        "LIVEKIT_URL",
        "LIVEKIT_API_KEY",
        "LIVEKIT_API_SECRET",
        "DEEPGRAM_API_KEY",
        "CARTESIA_API_KEY",
        "ELEVEN_API_KEY",
        "FI_PROJECT_NAME",
        "OTEL_SERVICE_NAME",
        "HF_TOKEN",
        "HUGGING_FACE_HUB_TOKEN",
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "ANTHROPIC_BASE_URL",
        "MISTRAL_API_KEY",
        "CO_API_KEY",
        "GROQ_API_KEY",
        "ELEVENLABS_API_KEY",
        "LANGSMITH_API_KEY",
        "LANGSMITH_TRACING",
        "LANGSMITH_PROJECT",
        "LANGSMITH_ENDPOINT",
        "LANGCHAIN_API_KEY",
        "LANGCHAIN_TRACING_V2",
        "LANGCHAIN_PROJECT",
        "LANGCHAIN_ENDPOINT",
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "AWS_REGION",
        "AWS_DEFAULT_REGION",
        "TAVILY_API_KEY",
    }
)
# Every value line below carries "FAKE", so any name holding it is a piece of a value.
FAKE_KEY_LINE = "FAKEk3yAAAAAbbbbbbbbCCCCCCCCdddddddd0123456789EEEEEEEEffffffffGG"
AROUND = ("A_BEFORE", "Z_AFTER")
# Each shape: a settings template, and the names a reader of it should give, no more.
TEMPLATE_SHAPES: dict[str, tuple[str, tuple[str, ...]]] = {
    "wrapped_bare_short_tail": (
        f"A_BEFORE=1\nSIGNING_KEY={FAKE_KEY_LINE}\n{FAKE_KEY_LINE}\nFAKEt4il=\nZ_AFTER=2\n",
        (*AROUND, "SIGNING_KEY"),
    ),
    "wrapped_once_short_tail": (
        f"A_BEFORE=1\nSIGNING_KEY={FAKE_KEY_LINE}\nFAKEt4il=\nZ_AFTER=2\n",
        (*AROUND, "SIGNING_KEY"),
    ),
    "bare_body_below_an_empty_setting": (
        f"A_BEFORE=1\nSIGNING_KEY=\n{FAKE_KEY_LINE}\nFAKEt4il=\nZ_AFTER=2\n",
        (*AROUND, "SIGNING_KEY"),
    ),
    "crlf_wrapped_short_tail": (
        f"A_BEFORE=1\r\nKEY={FAKE_KEY_LINE}\r\nFAKEcb=\r\nZ_AFTER=2\r\n",
        (*AROUND, "KEY"),
    ),
    "base64url_tail_with_underscore": (
        f"A_BEFORE=1\nJWK_D={FAKE_KEY_LINE}\nFAKE_url_tail_AAAAbbbbCCCCddddEEEEffff0123=\nZ_AFTER=2\n",
        (*AROUND, "JWK_D"),
    ),
    "base64url_line_below_an_empty_setting": (
        "A_BEFORE=1\nJWK_D=\nFAKE_url_tail_AAAAbbbbCCCCddddEEEEffff0123=\nZ_AFTER=2\n",
        (*AROUND, "JWK_D"),
    ),
    "base32_tail": (
        "A_BEFORE=1\nTOTP_SEED=FAKEBASE32AAAABBBBCCCCDDDDEEEE\nFAKEBASE32TAIL234567ABCDEFGH=\nZ_AFTER=2\n",
        (*AROUND, "TOTP_SEED"),
    ),
    "triple_double_quotes": (
        f'A_BEFORE=1\nTRIPLE="""\n{FAKE_KEY_LINE}\nFAKEtq=\n"""\nZ_AFTER=2\n',
        (*AROUND, "TRIPLE"),
    ),
    "triple_single_quotes": (
        f"A_BEFORE=1\nTRIPLE='''\n{FAKE_KEY_LINE}\nFAKEts=\n'''\nZ_AFTER=2\n",
        (*AROUND, "TRIPLE"),
    ),
    "escaped_single_quote": (
        f"A_BEFORE=1\nESC='it\\'s\n{FAKE_KEY_LINE}\nFAKEesc=\n'\nZ_AFTER=2\n",
        (*AROUND, "ESC"),
    ),
    "escaped_double_quote": ('A_BEFORE=1\nESC="say \\"hi\nFAKEesd=\n"\nZ_AFTER=2\n', (*AROUND, "ESC")),
    "quoted_value_left_open": ('A_BEFORE=1\nKEY="\nFAKEdq=\n"\nZ_AFTER=2\n', (*AROUND, "KEY")),
    "key_block_with_one_short_line": (
        "A_BEFORE=1\nPEM=-----BEGIN PRIVATE KEY-----\nFAKEpm=\n-----END PRIVATE KEY-----\nZ_AFTER=2\n",
        (*AROUND, "PEM"),
    ),
    "padded_tail_below_a_short_line": (
        "A_BEFORE=1\nKEY=FAKEshortline\nFAKEpad==\nZ_AFTER=2\n",
        (*AROUND, "KEY"),
    ),
    "key_block_opened_in_a_comment": (
        f"A_BEFORE=1\n#PEM=-----BEGIN PRIVATE KEY-----\n{FAKE_KEY_LINE}\nFAKEpc=\n"
        "-----END PRIVATE KEY-----\nZ_AFTER=2\n",
        AROUND,
    ),
    "line_joined_by_a_backslash": (
        f"A_BEFORE=1\nexport LONG={FAKE_KEY_LINE}\\\nFAKEbs=\nZ_AFTER=2\n",
        (*AROUND, "LONG"),
    ),
    "lines_joined_by_backslashes": (
        "A_BEFORE=1\nexport OPTS=--first \\\n  --second \\\n  FAKEthird=x\nZ_AFTER=2\n",
        (*AROUND, "OPTS"),
    ),
    "key_wrapped_below_a_joined_line": (
        f"A_BEFORE=1\nexport LONG={FAKE_KEY_LINE}\\\n{FAKE_KEY_LINE}\nFAKEt4il=\nZ_AFTER=2\n",
        (*AROUND, "LONG"),
    ),
    "line_separator_in_a_value": ("A_BEFORE=1\nKEY=abc\u2028FAKEls=\nZ_AFTER=2\n", (*AROUND, "KEY")),
    "form_feed_in_a_value": ("A_BEFORE=1\nKEY=abc\x0cFAKEff=\nZ_AFTER=2\n", (*AROUND, "KEY")),
    "byte_order_mark": ("\ufeffOPENAI_API_KEY=\nZ_AFTER=2\n", ("OPENAI_API_KEY", "Z_AFTER")),
    "escaped_backslash_before_the_closing_quote": (
        'A_BEFORE=1\nWIN="C:\\\\tmp\\\\"\nMID_NAME=3\nZ_AFTER=2\n',
        (*AROUND, "WIN", "MID_NAME"),
    ),
    "key_marker_in_an_inline_comment": (
        "A_BEFORE=1\nKEY=x # paste -----BEGIN RSA PRIVATE KEY----- here\nMID_NAME=3\nZ_AFTER=2\n",
        (*AROUND, "KEY", "MID_NAME"),
    ),
    "key_marker_in_a_comment_line": (
        "A_BEFORE=1\n# paste the key from -----BEGIN on\nMID_NAME=3\nZ_AFTER=2\n",
        (*AROUND, "MID_NAME"),
    ),
    "one_line_key_block": (
        "A_BEFORE=1\nKEY=-----BEGIN FAKE KEY-----FAKEbody-----END FAKE KEY-----\nMID_NAME=3\nZ_AFTER=2\n",
        (*AROUND, "KEY", "MID_NAME"),
    ),
    "word_names": (
        "apiKey=\njwtSecret=\nOPENAIAPIKEY=\nlowercasename=\nLANGCHAIN_TRACING_V2=\n"
        "NEXT_PUBLIC_SUPABASE_ANON_KEY=\n",
        (
            "apiKey",
            "jwtSecret",
            "OPENAIAPIKEY",
            "lowercasename",
            "LANGCHAIN_TRACING_V2",
            "NEXT_PUBLIC_SUPABASE_ANON_KEY",
        ),
    ),
    "export_quoted": (
        f'A_BEFORE=1\nexport KEY="{FAKE_KEY_LINE}\nFAKEex=\n"\nZ_AFTER=2\n',
        (*AROUND, "KEY"),
    ),
    "inline_comment_with_a_quote": (
        "A_BEFORE=1\nKEY=plain # don't\nMID_NAME=3\nKEY2=\"v\" # it's\nZ_AFTER=2\n",
        (*AROUND, "KEY", "MID_NAME", "KEY2"),
    ),
    "key_block_marked": (
        f"A_BEFORE=1\nPEM=-----BEGIN PRIVATE KEY-----\n{FAKE_KEY_LINE}\nFAKEpm=\n"
        "-----END PRIVATE KEY-----\nZ_AFTER=2\n",
        (*AROUND, "PEM"),
    ),
    "json_blob_over_lines": (
        'A_BEFORE=1\nSA={\n  "type": "service_account",\n  "private_key_id": "FAKEid",\n'
        '  "private_key": "-----BEGIN PRIVATE KEY-----\\nFAKEjs=\\n-----END PRIVATE KEY-----\\n"\n'
        "}\nZ_AFTER=2\n",
        (*AROUND, "SA"),
    ),
    "json_blob_on_one_line": (
        'A_BEFORE=1\nSA={"k":"FAKEjc=","p":"FAKEjc2="}\nZ_AFTER=2\n',
        (*AROUND, "SA"),
    ),
    "crlf_quoted": (
        f'A_BEFORE=1\r\nKEY="{FAKE_KEY_LINE}\r\nFAKEcr=\r\n"\r\nZ_AFTER=2\r\n',
        (*AROUND, "KEY"),
    ),
    "backtick_over_two_lines": (
        f"A_BEFORE=1\nKEY=`{FAKE_KEY_LINE}\nFAKEbt=`\nZ_AFTER=2\n",
        (*AROUND, "KEY"),
    ),
    "backtick_over_three_lines": (
        f"A_BEFORE=1\nKEY=`{FAKE_KEY_LINE}\n{FAKE_KEY_LINE}\nFAKEbt=`\nMID_NAME=3\nZ_AFTER=2\n",
        (*AROUND, "KEY", "MID_NAME"),
    ),
    "escaped_backtick": ("A_BEFORE=1\nESC=`say \\`hi\nFAKEebt=\n`\nZ_AFTER=2\n", (*AROUND, "ESC")),
    "encoded_line_ending_in_a_blank": (
        f"A_BEFORE=1\nKEY={FAKE_KEY_LINE} \nFAKEtb=\nZ_AFTER=2\n",
        (*AROUND, "KEY"),
    ),
    "encoded_line_ending_in_a_tab": (
        f"A_BEFORE=1\nKEY={FAKE_KEY_LINE}\t\nFAKEtt=\nZ_AFTER=2\n",
        (*AROUND, "KEY"),
    ),
    "encoded_line_ending_in_a_comment": (
        f"A_BEFORE=1\nKEY={FAKE_KEY_LINE} # paste the key here\nFAKEtc=\nZ_AFTER=2\n",
        (*AROUND, "KEY"),
    ),
}


def _name_problems(names: object, expected: tuple[str, ...]) -> tuple[list[int], list[str]]:
    """The lengths of the names that shouldn't be there, and the names missing. Lengths only,
    so a failure never prints a piece of a value."""
    found = set(names)  # type: ignore[call-overload]
    return sorted(len(name) for name in found - set(expected)), sorted(set(expected) - found)


@pytest.mark.parametrize("shape", sorted(TEMPLATE_SHAPES))
def test_a_template_shape_gives_its_names_and_no_value(shape: str) -> None:
    text, expected = TEMPLATE_SHAPES[shape]

    problems = _name_problems(scan_walk._template_names(text.encode("utf-8")), expected)

    assert problems == ([], [])


@pytest.mark.parametrize(
    "encoded",
    [
        lambda text: b"\xff\xfe" + text.encode("utf-16-le"),
        lambda text: b"\xfe\xff" + text.encode("utf-16-be"),
        lambda text: text.encode("latin-1"),
    ],
    ids=["utf16_little_endian", "utf16_big_endian", "latin1"],
)
def test_a_template_in_utf16_or_latin1_gives_its_names_and_no_value(
    tmp_path: Path, encoded: object
) -> None:
    # Not UTF-8 either way: a byte-order mark of UTF-16, or a Latin-1 `ü`.
    text = (
        f"OPENAI_API_KEY=1\nCITY=Zürich\nSIGNING_KEY={FAKE_KEY_LINE}\n{FAKE_KEY_LINE}\n"
        "FAKEt4il=\nGROQ_API_KEY=2\n"
    )
    expected = ("CITY", "GROQ_API_KEY", "OPENAI_API_KEY", "SIGNING_KEY")
    data = encoded(text)  # type: ignore[operator]
    (tmp_path / ".env.example").write_bytes(data)
    (tmp_path / "bot.py").write_text(CLIENT, encoding="utf-8")

    problems = _name_problems(scan_walk._template_names(data), expected)
    walked = _walk(tmp_path)
    # The walk keeps only the template's SDK names.
    kept = ("GROQ_API_KEY", "OPENAI_API_KEY")
    walked_problems = _name_problems(walked.agents[0].env_names, kept)

    assert problems == ([], [])
    assert walked.unread_files == 0
    assert walked_problems == ([], [])


def test_a_multi_line_value_in_a_template_is_never_a_name(tmp_path: Path) -> None:
    # Every line of a pasted key below carries "Fake"; the last base64 line of a key ends in
    # `=` padding, so it reads like a setting with an empty value.
    template = (
        "BEFORE_NAME=1\n"
        'QUOTED_KEY="-----BEGIN PRIVATE KEY-----\n'
        "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCFake01\n"
        "QuotedTailFake02=\n"
        "-----END PRIVATE KEY-----\"\n"
        "MIDDLE_NAME=2\n"
        "RAW_KEY=-----BEGIN PRIVATE KEY-----\n"
        "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCFake03\n"
        "RawTailFake04=\n"
        "-----END PRIVATE KEY-----\n"
        "SINGLE_QUOTED='first line\n"
        "SingleTailFake05=\n"
        "'\n"
        "BarePaddedFake06==\n"
        "WRAPPED_BLOB=MIIBIjANBgkqhkiG9w0BAQEFAAOCFake07\n"
        "hkiG9w0BAQEFAAOCAQ8AFake08=\n"
        "AFTER_NAME=3\n"
        "OPENAIAPIKEY=\n"
        "lowercasename=\n"
    )
    expected = (
        "AFTER_NAME",
        "BEFORE_NAME",
        "MIDDLE_NAME",
        "OPENAIAPIKEY",
        "QUOTED_KEY",
        "RAW_KEY",
        "SINGLE_QUOTED",
        "WRAPPED_BLOB",
        "lowercasename",
    )
    direct = scan_walk._template_names(template.encode("utf-8"))
    assert _name_problems(direct, expected) == ([], [])
    # The names around each value become SDK names, so the routes, which keep only those, still
    # show whether the reader found the lines before and after the value.
    swap = {
        "A_BEFORE": "OPENAI_API_KEY",
        "Z_AFTER": "GROQ_API_KEY",
        "BEFORE_NAME": "ANTHROPIC_API_KEY",
        "AFTER_NAME": "MISTRAL_API_KEY",
    }

    def swapped(text: str) -> str:
        for old, new in swap.items():
            text = text.replace(old, new)
        return text

    # Each shape in a repository of its own, so one shape's value can't hide another's.
    repos = {"mixed": (template, expected), **TEMPLATE_SHAPES}
    for shape, (text, _) in repos.items():
        (tmp_path / shape).mkdir()
        (tmp_path / shape / ".env.example").write_bytes(swapped(text).encode("utf-8"))
        (tmp_path / shape / "bot.py").write_text(KEYED_CLIENT, encoding="utf-8")

    for shape, (_, names) in repos.items():
        kept = tuple(sorted(name for name in map(swapped, names) if name in SDK_NAMES))
        [agent] = _walk(tmp_path / shape).agents
        described = describe_entry(tmp_path / shape, "bot.py", "", deadline=FOREVER)

        assert described is not None
        for found in (agent.env_names, described.env_names):
            problems = _name_problems(found, kept)
            assert (shape, problems) == (shape, ([], []))
            assert found == kept
            assert not any("FAKE" in name.upper() or "MIIE" in name for name in found), shape


def test_the_walks_hazard_look_stops_at_the_walks_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The build counts `agent.py` in `venv/`, which the walk itself skips.
    _write(tmp_path, {"bot.py": CLIENT, "venv/a/agent.py": "", "venv/b/agent.py": ""})
    [on_time] = _walk(tmp_path).agents
    assert on_time.build_may_stop == "agent_py"
    listed: list[str] = []
    real_walk = os.walk

    def counting(top, *args, **kwargs):
        for directory, directories, files in real_walk(top, *args, **kwargs):
            listed.extend(os.path.join(directory, name) for name in directories + files)
            yield directory, directories, files

    monkeypatch.setattr(scan_walk.os, "walk", counting)
    # On time while the walk reads its one file, past the deadline from then on.
    ticks = iter([0.0])

    [late] = walk_repo(tmp_path, deadline=10.0, clock=lambda: next(ticks, 100.0)).agents

    assert (late.entry, late.build_may_stop) == ("bot.py", "")
    assert not any(path.endswith("agent.py") for path in listed)


def test_build_hazard_is_bounded_and_asked_once_per_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert scan_walk._HAZARD_ENTRIES == 200_000
    _write(tmp_path, {f"bot_{index}.py": CLIENT for index in range(5)})
    for index in range(30):
        (tmp_path / "venv" / f"pkg_{index:02d}").mkdir(parents=True)
    entries: list[str] = []
    real_walk = os.walk

    def counting(top, *args, **kwargs):
        for directory, directories, files in real_walk(top, *args, **kwargs):
            entries.extend(os.path.join(directory, name) for name in directories + files)
            yield directory, directories, files

    monkeypatch.setattr(scan_walk.os, "walk", counting)
    venv = os.path.join(tmp_path, "venv") + os.sep

    hazards: dict[str, str] = {}
    result = walk_repo(tmp_path, deadline=FOREVER, hazards=hazards)
    for _ in range(2):
        describe_entry(tmp_path, "bot_0.py", "", deadline=FOREVER, hazards=hazards)

    # Five root agents and two descriptions share the root: its skipped `venv/` is looked
    # through once.
    assert len(result.agents) == 5
    assert hazards == {"": ""}
    assert sum(path.startswith(venv) for path in entries) == 30

    # Two `agent.py` files, each 15 folders down: finding both visits about 30 entries.
    for branch in ("a", "b"):
        _write(tmp_path, {"/".join(["deep", *[branch] * 15, "agent.py"]): ""})
    entries.clear()
    monkeypatch.setattr(scan_walk, "_HAZARD_ENTRIES", 10)
    assert build_hazard(tmp_path, "deep") == ""
    assert len(entries) <= 11

    monkeypatch.setattr(scan_walk, "_HAZARD_ENTRIES", 200_000)
    assert build_hazard(tmp_path, "deep") == "agent_py"

    entries.clear()
    assert build_hazard(tmp_path, "deep", deadline=0.0, clock=lambda: 1.0) == ""
    # The folder's own listing and the one the clock is checked after, never the rest.
    assert len(entries) <= 3


def _ordered_walk(real_walk, *, descending: bool, listed: list[str]):
    """``os.walk`` with each folder's subfolders handed over in one forced order, recording every
    file name it lists."""

    def walk(*args, **kwargs):
        for here, directories, files in real_walk(*args, **kwargs):
            directories.sort(reverse=descending)
            listed.extend(files)
            yield here, directories, files

    return walk


@pytest.mark.parametrize("below", ["", "x/"], ids=["top", "nested"])
@pytest.mark.parametrize("case", ["found", "stopped"])
def test_a_hazard_look_stopped_by_its_cap_gives_one_answer_in_any_listing_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str, below: str
) -> None:
    """The look goes in name order whatever order the file system lists folders in, so where its
    cap stops it is the same everywhere. Both orders are forced, at the folder the look starts
    from and a level below it."""
    if case == "found":
        # Name order reaches both agent.py files before the big folder.
        _files(tmp_path, {f"{below}a/agent.py": "", f"{below}b/agent.py": ""})
        _files(tmp_path, {f"{below}z/f{index:02}": "" for index in range(50)})
    else:
        # Name order meets the big folder first and stops there, before either agent.py.
        _files(tmp_path, {f"{below}a/f{index:02}": "" for index in range(50)})
        _files(tmp_path, {f"{below}b/agent.py": "", f"{below}c/agent.py": ""})
    monkeypatch.setattr(scan_walk, "_HAZARD_ENTRIES", 20)
    real_walk = os.walk
    answers, seen = [], []

    for descending in (False, True):
        listed: list[str] = []
        monkeypatch.setattr(scan_walk.os, "walk", _ordered_walk(real_walk, descending=descending, listed=listed))
        answers.append(scan_walk.build_hazard(tmp_path, ""))
        seen.append(listed.count("agent.py"))

    if case == "found":
        assert answers == ["agent_py", "agent_py"]
    else:
        assert answers == ["", ""]
        # The "" is the cap's, not a look that missed them: neither agent.py was ever listed.
        assert seen == [0, 0]


def test_the_prompt_files_listed_are_capped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert scan_walk._MAX_PROMPT_PATHS == 20_000
    _write(tmp_path, {"bot.py": CLIENT, **{f"prompts/p{index}.txt": "x\n" for index in range(5)}})
    monkeypatch.setattr(scan_walk, "_MAX_PROMPT_PATHS", 3)

    [agent] = _walk(tmp_path).agents

    assert agent.prompt_files == 3


def _decision_table_sources(row: str) -> tuple[str, ...]:
    """One row's files from the framework check's own decision table, read from its test."""
    tree = ast.parse((Path(__file__).parent / "test_framework_detection.py").read_text())
    test = next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "test_decision_table"
    )
    table = test.decorator_list[0]
    assert isinstance(table, ast.Call)
    ids = next(keyword.value for keyword in table.keywords if keyword.arg == "ids")
    index = ast.literal_eval(ids).index(row)
    rows = table.args[1]
    assert isinstance(rows, ast.List)
    sources, _ = rows.elts[index].elts  # type: ignore[attr-defined]
    return ast.literal_eval(sources)


def test_a_chat_model_alone_is_a_candidate(tmp_path: Path) -> None:
    [source] = _decision_table_sources("model_alone")
    _write(tmp_path, {"bot.py": source})

    result = _walk(tmp_path)

    [agent] = result.agents
    assert (agent.entry, agent.sign, agent.builds) == ("bot.py", "model", ())
    assert result.candidate_outside_side
    assert ("model langchain", "bot.py", 2) in agent.evidence


def test_a_chat_model_beside_a_stronger_agent_is_not_listed(tmp_path: Path) -> None:
    chat_model = "from langchain_openai import ChatOpenAI\nChatOpenAI()\n"
    _write(
        tmp_path,
        {
            "svc/pyproject.toml": "",
            "svc/graph.py": GRAPH,
            "svc/helper.py": chat_model,
            "other/pyproject.toml": "",
            "other/chain.py": chat_model,
        },
    )

    result = _walk(tmp_path)

    assert {agent.entry: agent.sign for agent in result.agents} == {
        "svc/graph.py": "framework",
        "other/chain.py": "model",
    }


def test_a_deeper_project_does_not_move_an_agents_folder(tmp_path: Path) -> None:
    """The platform keys an agent on repo and subfolder, so adding an unrelated project with
    its own agent must not move the first agent's folder."""
    project = "[project]\nname = 'x'\n"
    _write(tmp_path, {"pyproject.toml": project, "src/app/agent.py": GRAPH})
    alone = _walk(tmp_path)
    assert {agent.entry: agent.subfolder for agent in alone.agents} == {"src/app/agent.py": ""}

    _write(tmp_path, {"plugins/x/pyproject.toml": project, "plugins/x/agent.py": GRAPH})
    beside = _walk(tmp_path)
    assert {agent.entry: agent.subfolder for agent in beside.agents} == {
        "src/app/agent.py": "",
        "plugins/x/agent.py": "plugins/x",
    }


def test_side_folders_cannot_use_up_the_file_cap_before_the_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The customer's own code is read first; a big tests folder sorted ahead of the agent
    no longer hides it behind the file cap. Each test file imports something, so it counts."""
    monkeypatch.setattr(scan_walk, "_MAX_JOINED", 10)
    _write(tmp_path, {f"tests/test_{index:02}.py": "import os\n" for index in range(25)})
    _write(tmp_path, {"zz_agent/agent.py": GRAPH})

    result = _walk(tmp_path)

    assert "zz_agent/agent.py" in _entries(result)
    assert result.stopped == "limit"


@pytest.mark.parametrize("shape", ["linked_template", "unterminated_py", "long_line_py", "over_size_py"])
def test_one_unreadable_file_does_not_stop_an_ai_rows_description(tmp_path: Path, shape: str) -> None:
    """The row was paid for: a bad file marks it partial, and the reading goes on."""
    _write(
        tmp_path,
        {
            "app/bot.py": GRAPH + "import os\nos.getenv('OPENAI_API_KEY')\n",
            "app/z_tool.py": "import os\nos.getenv('BOT_MODEL')\n",
        },
    )
    if shape == "linked_template":
        (tmp_path / "outside.env").write_text("SEARCH_KEY=x\n", encoding="utf-8")
        (tmp_path / "app/.env.example").symlink_to(tmp_path / "outside.env")
    elif shape == "unterminated_py":
        (tmp_path / "app/a_gen.py").write_text("x = '''never closed\n", encoding="utf-8")
    elif shape == "long_line_py":
        (tmp_path / "app/a_gen.py").write_text("x = 1  # " + "y" * 70_000 + "\n", encoding="utf-8")
    else:
        (tmp_path / "app/a_gen.py").write_text("x = 1\n" * 300_000, encoding="utf-8")

    candidate = describe_entry(tmp_path, "app/bot.py", "app", deadline=FOREVER)

    assert candidate is not None
    assert candidate.partial is True
    assert {"OPENAI_API_KEY", "BOT_MODEL"} <= set(candidate.env_names)
    assert "langgraph" in candidate.builds


def test_every_file_is_read_in_exactly_one_pass(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The two passes split the files: together they give each file once."""
    _write(
        tmp_path,
        {
            "agent.py": GRAPH,
            "app/.env.example": "A=1\n",
            "app/test_helpers.py": "x = 1\n",
            "app/conftest.py": "x = 1\n",
            "tests/test_a.py": "x = 1\n",
            "tests/.env.example": "B=1\n",
            "examples/demo/agent.py": GRAPH,
            "pkg/sub/mod.py": "x = 1\n",
            "pkg/sub/tests/test_b.py": "x = 1\n",
            "zz_app/.env.example": "C=1\n",
        },
    )
    seen: list[str] = []
    take = scan_walk._Walk._take

    def counting(self, directory, folder, name):
        seen.append(scan_walk._join(folder, name))
        return take(self, directory, folder, name)

    monkeypatch.setattr(scan_walk._Walk, "_take", counting)
    _walk(tmp_path)

    every = sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*") if p.is_file())
    assert sorted(seen) == every
    assert len(seen) == len(set(seen))
    # A settings template is read with its folder's own code, before every side file: here
    # one in a folder that sorts after tests/, which a side-pass template would follow.
    assert seen.index("zz_app/.env.example") < seen.index("tests/test_a.py")
    assert seen.index("app/.env.example") < seen.index("app/test_helpers.py")


def test_a_template_beside_the_agent_is_read_before_a_big_tests_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(scan_walk, "_MAX_JOINED", 10)
    _write(tmp_path, {f"tests/test_{index:02}.py": "import os\n" for index in range(25)})
    _write(tmp_path, {"zz_agent/agent.py": GRAPH, "zz_agent/.env.example": "OPENAI_API_KEY=\n"})

    result = _walk(tmp_path)

    assert "OPENAI_API_KEY" in _agent(result, "zz_agent/agent.py").env_names


def test_a_reader_fault_on_every_file_logs_one_trace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _write(tmp_path, {f"m{index}.py": "x = 1\n" for index in range(5)})

    def broken(data: bytes, shadowed: object, path: str = "") -> object:
        raise LookupError("a fault in the kit's reader")

    monkeypatch.setattr(scan_walk, "_python_facts", broken)
    with caplog.at_level("WARNING", logger=scan_walk.logger.name):
        result = _walk(tmp_path)

    assert result.unread_files == 5
    assert caplog.text.count("a file's reader failed") == 1
    assert "LookupError" in caplog.text


def test_a_reader_fault_on_every_described_file_logs_one_trace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _write(tmp_path, {"app/bot.py": GRAPH, **{f"app/m{index}.py": "x = 1\n" for index in range(5)}})

    def broken(data: bytes, shadowed: object, path: str = "") -> object:
        raise LookupError("a fault in the kit's reader")

    monkeypatch.setattr(scan_walk, "_python_facts", broken)
    with caplog.at_level("WARNING", logger=scan_walk.logger.name):
        candidate = describe_entry(tmp_path, "app/bot.py", "app", deadline=FOREVER)

    assert candidate is not None and candidate.partial is True
    assert caplog.text.count("a file's reader failed") == 1


def test_the_step_after_the_walk_watches_the_clock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A crafted shape, small: many files that build a client, each importing a web of modules.
    Joining them into agents must stop at its deadline and end as a clock stop, never run on
    to the helper's hard stop."""
    files = {
        f"pkg/m{index}.py": "".join(f"from .m{(index * 7 + step) % 200} import x\n" for step in range(1, 6))
        for index in range(200)
    }
    files.update(
        {
            f"pkg/c{index}.py": CLIENT + "".join(f"from .m{(index * 3 + step) % 200} import x\n" for step in range(5))
            for index in range(50)
        }
    )
    _write(tmp_path, files)

    complete = _walk(tmp_path)
    assert complete.stopped == "" and complete.agents

    monkeypatch.setattr(scan_walk, "_RESULT_GRACE", 0.0)
    calls: list[int] = []

    def clock() -> float:
        calls.append(1)
        return float(len(calls))

    # Each file read checks the clock once, so this deadline lets the walk finish and then
    # gives the join only a few checks.
    timed = walk_repo(tmp_path, deadline=float(len(files) + 5), clock=clock)

    assert timed.stopped == "clock"
    assert timed.agents == ()
    assert len(calls) < len(files) + 50


def test_the_step_after_the_walk_holds_a_bounded_number_of_edges(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A crafted shape, small: every candidate imports one package that re-exports modules, so
    each candidate reaches every other and the pairs grow with the square of the candidates."""
    files = {"pkg/__init__.py": "".join(f"from .m{index} import x\n" for index in range(20))}
    files.update({f"pkg/m{index}.py": "x = 1\n" for index in range(20)})
    files.update({f"c{index}.py": CLIENT + "import pkg\nfrom pkg import x\n" for index in range(30)})
    files.update({f"pkg/m{index}.py": CLIENT for index in range(20, 40)})
    files["pkg/__init__.py"] += "".join(f"from .m{index} import x\n" for index in range(20, 40))
    _write(tmp_path, files)

    assert _walk(tmp_path).stopped == ""

    monkeypatch.setattr(scan_walk, "_MAX_EDGES", 10)
    bounded = _walk(tmp_path)

    assert bounded.stopped == "limit"
    assert bounded.agents == ()


# A UTF-16 byte-order mark followed by an odd number of bytes: the decoder can't read it. The
# same template with its last byte pair whole can.
EVEN_UTF16_TEMPLATE = b"\xff\xfe" + "OPENAI_API_KEY=1\n".encode("utf-16-le")
ODD_UTF16_TEMPLATE = EVEN_UTF16_TEMPLATE[:-1]


def test_a_template_the_decoder_rejects_marks_the_row_short(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    with pytest.raises(UnicodeDecodeError):
        scan_walk._template_names(ODD_UTF16_TEMPLATE)
    # The entry, and a file after the template that is still read: its setting is kept.
    _write(
        tmp_path,
        {
            "app/bot.py": KEYED_CLIENT,
            "app/tool.py": "import os\nos.getenv('TOOL_KEY')\n",
        },
    )
    (tmp_path / "app" / ".env.example").write_bytes(EVEN_UTF16_TEMPLATE)
    readable = describe_entry(tmp_path, "app/bot.py", "app", deadline=FOREVER)
    (tmp_path / "app" / ".env.example").write_bytes(ODD_UTF16_TEMPLATE)

    with caplog.at_level("WARNING", logger=scan_walk.logger.name):
        rejected = describe_entry(tmp_path, "app/bot.py", "app", deadline=FOREVER)

    assert readable is not None and readable.partial is False
    assert set(readable.env_names) == {"OPENAI_API_KEY", "TOOL_KEY"}
    assert rejected is not None and rejected.partial is True
    assert set(rejected.env_names) == {"TOOL_KEY"}
    # Short because the decoder rejected it, not because the kit's reader failed.
    assert "agent description:" not in caplog.text


def test_the_walks_summary_line_counts_reader_faults_apart_from_unread_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _write(tmp_path, {f"m{index}.py": "x = 1\n" for index in range(3)})
    # An ordinary unreadable file: the tokenizer rejects it, which is no fault of the kit's.
    _write(tmp_path, {"unterminated.py": "x = '''never closed\n"})
    real = scan_walk._python_facts

    def broken(data: bytes, shadowed: frozenset[str], path: str = "") -> object:
        if data == b"x = 1\n":
            raise LookupError("a fault in the kit's reader")
        return real(data, shadowed, path)

    monkeypatch.setattr(scan_walk, "_python_facts", broken)
    with caplog.at_level("INFO", logger=scan_walk.logger.name):
        _walk(tmp_path)

    assert "unread=4 reader_faults=3 " in caplog.text


def test_a_fault_in_the_description_keeps_what_was_read_and_logs_the_trace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The description runs after the model was paid for, so a fault in the kit that escapes
    it keeps what was read, as a partial row, instead of ending the scan in a paid retry. The
    fault raised is outside the per-file catch, so only `describe_entry`'s own catch holds it."""
    _write(
        tmp_path,
        {
            "app/bot.py": CLIENT,
            "app/a_first.py": "import os\nos.getenv('FIRST_KEY')\n",
            "app/z_last.py": "x = 1\n",
        },
    )
    take = scan_walk._Description._take
    calls: list[str] = []

    def failing_after_the_first(self: object, directory: str, folder: str, name: str) -> None:
        calls.append(name)
        if len(calls) > 1:
            raise RuntimeError("a fault in the kit")
        take(self, directory, folder, name)  # type: ignore[arg-type]

    monkeypatch.setattr(scan_walk._Description, "_take", failing_after_the_first)
    with caplog.at_level("WARNING", logger=scan_walk.logger.name):
        candidate = describe_entry(tmp_path, "app/bot.py", "app", deadline=FOREVER)

    assert calls[0] == "a_first.py"
    assert candidate is not None
    assert (candidate.entry, candidate.subfolder, candidate.partial) == ("app/bot.py", "app", True)
    assert "FIRST_KEY" in candidate.env_names
    assert "agent description stopped" in caplog.text
    assert "RuntimeError: a fault in the kit" in caplog.text


# -- what the walk and its join keep (TH-9449), and its one capped reader (TH-9450) ----------


def _unique_parts() -> Iterator[str]:
    first = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ_"
    rest = first + "0123456789"
    return ("".join(name) for name in itertools.product(first, rest, rest))


def _crafted(parts: Iterator[str]) -> str:
    """200 imports of 64 unique three-letter parts: the most kept for the bytes read."""
    return "".join("import " + ".".join(next(parts) for _ in range(64)) + "\n" for _ in range(200))


def _files(root: Path, files: dict[str, str]) -> None:
    for relative, content in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


def _shape(root: Path, shape: str) -> None:
    """Sixteen repository shapes, small, each growing one thing the walk or its join keeps."""
    if shape == "empty":
        _files(root, {f"p{index % 3}/m{index:03}.py": "" for index in range(300)})
    elif shape == "plain_imports":
        # Nine-character names: the allocator gives each 64 bytes, more than its size asked for.
        _files(root, {f"m{i:02}.py": "".join(f"import mod{i:02}_{n:03}\n" for n in range(200)) for i in range(60)})
    elif shape == "dotted_imports":
        _files(
            root,
            {f"m{i:02}.py": "".join(f"import pkg{i}_{n}.sub{n}.mod{n}\n" for n in range(200)) for i in range(60)},
        )
    elif shape == "from_import":
        _files(
            root,
            {
                f"m{i:02}.py": "from pkg.mod import (" + ", ".join(f"name_{i}_{n}" for n in range(300)) + ")\n"
                for i in range(60)
            },
        )
    elif shape == "long_names":
        _files(
            root,
            {
                f"m{i:02}.py": "".join(
                    "import " + ".".join([f"n{i}_{n}" + "q" * 250] * 16) + "\n" for n in range(200)
                )
                for i in range(20)
            },
        )
    elif shape == "settings":
        _files(
            root,
            {
                f"m{i:02}.py": "import os\n" + "".join(f"os.getenv('E{i}_{n}_{'X' * 120}')\n" for n in range(200))
                for i in range(60)
            },
        )
    elif shape == "wide_names":
        _files(
            root,
            {
                f"m{i:02}.py": "".join(f"import 変数変数変数変数{i}_{n}.модульмодуль{n}\n" for n in range(200))
                for i in range(60)
            },
        )
    elif shape == "crafted":
        parts = _unique_parts()
        _files(root, {f"m{i:02}.py": _crafted(parts) for i in range(12)})
    elif shape == "templates":
        _files(
            root,
            {f"f{i:03}/.env.example": "".join(f"S{i}_{n}_NAME=\n" for n in range(200)) for i in range(200)},
        )
    elif shape == "graphs":
        _files(
            root,
            {
                f"g{i:02}/langgraph.json": json.dumps(
                    {"graphs": {f"x{n}": f"./deep/m{n}_{'y' * 40}.py:graph" for n in range(200)}}
                )
                for i in range(20)
            },
        )
    elif shape == "comb_and_trunk":
        _files(root, {"/".join(f"c{c}d{d}" for d in range(100)) + "/m.py": "" for c in range(40)})
        trunk = "/".join(f"t{d}" for d in range(100))
        for depth in range(1, 101):
            _files(root, {"/".join(trunk.split("/")[:depth]) + "/pyproject.toml": ""})
        _files(root, {f"{trunk}/leaf{n}/bot.py": "import os\nOpenAI()\n" for n in range(20)})
    elif shape == "importers_and_candidates":
        deep = "/".join(f"level{d:02}_{'z' * 20}" for d in range(30))
        _files(root, {f"{deep}/mod{n:03}.py": "" for n in range(200)})
        _files(
            root,
            {f"{deep}/imp{n:02}.py": "".join(f"from . import mod{k:03}\n" for k in range(200)) for n in range(50)},
        )
        # Candidates that reach the importers, and many that reach nothing: the join's shares
        # and import lists outweigh its fixed part.
        _files(root, {f"{deep}/c{n:02}.py": f"from . import imp{n:02}\nOpenAI()\n" for n in range(50)})
        _files(root, {f"tiny/c{n:04}.py": "OpenAI()\n" for n in range(5_000)})
    elif shape == "project_per_file":
        for index in range(300):
            _files(root, {f"proj{index:03}/pyproject.toml": "", f"proj{index:03}/m.py": "x = 1\n"})
    elif shape == "rows_and_broom":
        _files(root, {f"a{n:02}.py": "OpenAI()\n" for n in range(50)})
        _files(
            root,
            {
                f"lib/m{i:03}.py": "import os\n" + "".join(f"os.getenv('L{i}_{n}')\n" for n in range(100))
                for i in range(100)
            },
        )
        chain = root / "broom"
        for depth in range(50):
            chain = chain / f"d{depth}"
            for sibling in range(20):
                (chain.parent / f"s{depth}_{sibling}").mkdir(parents=True, exist_ok=True)
        chain.mkdir(parents=True, exist_ok=True)
    elif shape == "one_name_files":
        _files(root, {"a.py": "OpenAI()\n"})
        _files(root, {f"n/f{n:04}.py": f"os.getenv('N{n:05}')\n" for n in range(2_000)})
    elif shape == "levels_over_256":
        # Each import's level is an int of its own, and each client's line number too.
        dots = "." * 300
        _files(
            root,
            {
                f"m{i:02}.py": "".join(f"from {dots}m{n} import x\n" for n in range(200)) + "OpenAI()\n" * 100
                for i in range(60)
            },
        )
    elif shape == "typescript_agent":
        _files(
            root,
            {
                "package.json": json.dumps(
                    {
                        "name": "screener",
                        "main": "dist/main.js",
                        "scripts": {"start": "node dist/main.js"},
                    }
                ),
                ".env.example": "AGENTCC_MODEL=gpt-4o-mini\nAGENTCC_API_KEY=\nAGENTCC_BASE_URL=\n",
                "src/main.ts": (
                    "import { loadConfig } from './config.js';\n"
                    "import { createGraph } from './graph.js';\n"
                    "const cfg = loadConfig(process.env);\n"
                    "export const app = createGraph(cfg);\n"
                ),
                "src/config.ts": (
                    "export function loadConfig(env: Record<string, string | undefined>) {\n"
                    "  const model = env.AGENTCC_MODEL?.trim() || 'gpt-4o-mini';\n"
                    "  const apiKey = env.AGENTCC_API_KEY?.trim();\n"
                    "  if (!apiKey) throw new Error('missing');\n"
                    "  const baseUrl = env.AGENTCC_BASE_URL?.trim() || undefined;\n"
                    "  return { model, apiKey, baseUrl };\n"
                    "}\n"
                ),
                "src/graph.ts": (
                    "import { StateGraph } from '@langchain/langgraph';\n"
                    "import { ToolNode } from '@langchain/langgraph/prebuilt';\n"
                    "import { ChatOpenAI } from '@langchain/openai';\n"
                    "import { tools } from './tools.js';\n"
                    "export function createGraph(cfg: any) {\n"
                    "  const llm = new ChatOpenAI({ model: cfg.model, apiKey: cfg.apiKey });\n"
                    "  const node = new ToolNode(tools);\n"
                    "  return new StateGraph<any>(cfg).addNode('tools', node).compile();\n"
                    "}\n"
                ),
                "src/tools.ts": (
                    "import { tool } from '@langchain/core/tools';\n"
                    + "".join(
                        f"export const t{i} = tool(async () => 'ok', {{ name: 'tool_{i}' }});\n"
                        for i in range(6)
                    )
                    + "export const tools = [t0, t1, t2, t3, t4, t5];\n"
                ),
                **{
                    f"src/helpers/h{i:02}.ts": (
                        "import { t0 } from '../tools.js';\n"
                        + "".join(
                            f"export const v{i}_{k} = process.env.TS_HELPER_{i:02}_{k:02}_{'X' * 40};\n"
                            for k in range(30)
                        )
                        + f"export function helper{i}(x: string) {{ return x + String(t0); }}\n"
                    )
                    for i in range(60)
                },
            },
        )
    else:
        raise AssertionError(shape)


SHAPES = [
    "empty",
    "plain_imports",
    "dotted_imports",
    "from_import",
    "long_names",
    "settings",
    "wide_names",
    "crafted",
    "templates",
    "graphs",
    "comb_and_trunk",
    "importers_and_candidates",
    "project_per_file",
    "rows_and_broom",
    "one_name_files",
    "levels_over_256",
    "typescript_agent",
]
ORDINARY = [*SHAPES[1:7], "typescript_agent"]


def _allocated(size: int) -> int:
    """The block a request of ``size`` gets: pymalloc's 16-byte classes up to 512, then glibc's
    malloc (an 8-byte header, 16-byte alignment, 32 at least), as on the Linux sandbox. Kept
    apart from the code's own `_block`, so a fault in that can't hide here."""
    if size <= 512:
        return max(16, (size + 15) // 16 * 16)
    return max(32, (size + 8 + 15) // 16 * 16)


def _rounded_live() -> int:
    """What is alive that was allocated while tracing, each block rounded as allocated."""
    return sum(_allocated(trace.size) for trace in tracemalloc.take_snapshot().traces)


def _largest_parse_peak(root: Path) -> int:
    py_files = sorted(root.rglob("*.py"), key=lambda path: path.stat().st_size)
    js_files = sorted(
        (
            path
            for suffix in scan_walk._SCRIPT_SUFFIXES
            for path in root.rglob(f"*{suffix}")
        ),
        key=lambda path: path.stat().st_size,
    )
    peak = 0
    for target, reader in (
        (py_files[-1] if py_files else None, lambda data, _p: scan_walk._python_facts(data, frozenset())),
        (js_files[-1] if js_files else None, lambda data, p: scan_walk._script_facts(data, p)),
    ):
        if target is None:
            continue
        tracemalloc.start()
        try:
            base = tracemalloc.get_traced_memory()[0]
            tracemalloc.reset_peak()
            reader(target.read_bytes(), target.relative_to(root).as_posix())
            peak = max(peak, tracemalloc.get_traced_memory()[1] - base)
        finally:
            tracemalloc.stop()
    return peak


def _hazard_peak(root: Path) -> int:
    """A build hazard's own look at the root, the biggest any row's can be: bounded on its own
    (`_HAZARD_PATH_BYTES`), not charged."""
    tracemalloc.start()
    try:
        base = tracemalloc.get_traced_memory()[0]
        tracemalloc.reset_peak()
        scan_walk.build_hazard(root, "")
        return tracemalloc.get_traced_memory()[1] - base
    finally:
        tracemalloc.stop()


# Run in a fresh interpreter by `_measure`: this module, then one measure of the folder given.
_MEASURE_IN_A_FRESH_PROCESS = """
import json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import test_scan_walk
print(json.dumps(test_scan_walk._measure_here(Path(sys.argv[2]))))
"""


def _measure(root: Path) -> dict[str, int]:
    """`_measure_here` in a fresh interpreter, where no other thread runs. In this one, a server
    or loop an earlier test left running can allocate while the walk is measured, and what it
    holds would be charged to the walk."""
    done = subprocess.run(
        [sys.executable, "-c", _MEASURE_IN_A_FRESH_PROCESS, str(Path(__file__).parent), str(root)],
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
    )
    assert done.returncode == 0, done.stderr[-4000:]
    return json.loads(done.stdout.splitlines()[-1])


def _measure_here(root: Path) -> dict[str, int]:
    """Walk and join ``root`` under tracemalloc: what was charged, what is really kept."""
    gc.collect()
    tracemalloc.start()
    try:
        walk = scan_walk._Walk(root, deadline=FOREVER, clock=lambda: 0.0)
        walk.run()
        walk_peak = tracemalloc.get_traced_memory()[1]
        gc.collect()
        after_walk = tracemalloc.get_traced_memory()[0]
        tracemalloc.reset_peak()
        result = walk.result(upload=False)
        join_peak = tracemalloc.get_traced_memory()[1]
        gc.collect()
        live = _rounded_live()
    finally:
        tracemalloc.stop()
    join_charged = scan_walk._JOIN_BASE
    join_charged += sum(scan_walk._held_for_join(path, facts) for path, facts in walk.facts.items())
    join_charged += sum(scan_walk._join_share(target) for target in walk.graphs)
    assert result.stopped == ""
    return {
        "charged": walk.reader.held,
        "live": live,
        "walk_peak": walk_peak,
        "join_rise": join_peak - after_walk,
        "join_charged": join_charged,
    }


@pytest.mark.parametrize("shape", SHAPES)
def test_what_is_charged_is_never_below_what_the_walk_and_its_join_keep(
    tmp_path: Path, shape: str
) -> None:
    """Checked against tracemalloc on CPython 3.12, the kit's Python, with each live block
    rounded as the allocator rounds it (`_block`). The sizes in the estimate are 3.12's."""
    _shape(tmp_path, shape)
    parse_peak = _largest_parse_peak(tmp_path)
    hazard_peak = _hazard_peak(tmp_path)

    seen = _measure(tmp_path)

    assert seen["live"] <= seen["charged"], seen
    assert seen["join_rise"] <= seen["join_charged"] + hazard_peak, (seen, hazard_peak)
    assert seen["walk_peak"] <= seen["charged"] + parse_peak + 1_048_576, seen
    if shape in ORDINARY:
        # High, but not so high that an ordinary repository is cut early.
        assert seen["charged"] <= 2.5 * seen["live"], seen


def test_the_walk_stops_at_what_it_keeps_not_at_how_many_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parts = _unique_parts()
    crafted = _crafted(parts)
    _files(tmp_path / "crafted", {f"m{index:02}.py": _crafted(parts) for index in range(12)})
    _files(tmp_path / "small", {f"m{index:02}.py": "" for index in range(12)})
    one = scan_walk._held_facts("m00.py", scan_walk._python_facts(crafted.encode(), frozenset()))
    monkeypatch.setattr(scan_walk, "_MAX_HELD", scan_walk._JOIN_BASE + 6 * one)

    stopped = _walk(tmp_path / "crafted")
    whole = _walk(tmp_path / "small")

    assert stopped.stopped == "limit"
    # The file whose charge crossed the budget is kept nowhere and isn't counted unread.
    assert stopped.unread_files == 0
    assert whole.stopped == ""


def test_many_small_files_are_read_whole_and_only_joined_files_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A 40,000-file cap used to stop here, with the agent the last file read."""
    for folder in range(201):
        package = tmp_path / "small" / f"p{folder:03}"
        package.mkdir(parents=True)
        for index in range(200):
            (package / f"m{index:03}.py").touch()
    _files(tmp_path / "small", {"zz_agent/agent.py": GRAPH})
    _files(tmp_path / "importing", {f"m{index:02}.py": "import os\n" for index in range(12)})

    with caplog.at_level("INFO", logger=scan_walk.logger.name):
        small = _walk(tmp_path / "small")
    monkeypatch.setattr(scan_walk, "_MAX_JOINED", 10)
    importing = _walk(tmp_path / "importing")

    assert small.stopped == ""
    assert _entries(small) == ["zz_agent/agent.py"]
    assert "files_read=40201 " in caplog.text
    assert importing.stopped == "limit"


# For each thing kept: two repositories that differ only in it, and which measure shows it:
# what is live after the join, the walk's peak (the folders `os.walk` holds until it enters
# them), or the join's own rise (what the join builds for the files it reaches).
KEPT = {
    "templates": "live",
    "graphs": "live",
    "prompt_paths": "live",
    "project_sets": "live",
    "pending_folders": "walk_peak",
    "edges": "join",
    "join_share": "join",
    "import_levels": "live",
    "line_numbers": "live",
}


def _kept_pair(with_it: Path, without: Path, structure: str) -> None:
    if structure == "templates":
        _files(with_it, {f"f{i:02}/.env.example": "".join(f"N{i}_{n}=\n" for n in range(100)) for i in range(40)})
        _files(without, {f"f{i:02}/readme.txt": "x\n" for i in range(40)})
    elif structure == "graphs":
        graphs = {"graphs": {f"g{n}": f"./m{n}_{'y' * 30}.py:graph" for n in range(200)}}
        _files(with_it, {f"a{i}/langgraph.json": json.dumps(graphs) for i in range(10)})
        _files(without, {f"a{i}/langgraph.json": "{}" for i in range(10)})
    elif structure == "prompt_paths":
        _files(with_it, {f"prompts/prompt_{n:04}_{'p' * 60}.txt": "" for n in range(500)})
        _files(without, {f"others/other_{n:04}_{'p' * 60}.txt": "" for n in range(500)})
    elif structure == "project_sets":
        for index in range(200):
            _files(with_it, {f"p{index:03}/pyproject.toml": "", f"p{index:03}/m.py": "", f"p{index:03}/n.py": ""})
            _files(without, {f"p{index:03}/m.py": "", f"p{index:03}/n.py": ""})
    elif structure == "pending_folders":
        for root, siblings in ((with_it, 20), (without, 0)):
            chain = root
            for depth in range(40):
                chain = chain / f"d{depth}"
                for sibling in range(siblings):
                    (chain.parent / f"s{depth}_{sibling}_{'w' * 30}").mkdir(parents=True)
            chain.mkdir(parents=True)
    elif structure == "edges":
        # One candidate reaches 200 files that each import the other 199: the join keeps an
        # import list for each. Without, the same files import nothing.
        web = {f"m{n:03}.py": "".join(f"import m{k:03}\n" for k in range(200) if k != n) for n in range(200)}
        _files(with_it, {"bot.py": "import m000\nOpenAI()\n", **web})
        _files(without, {"bot.py": "OpenAI()\n", **{name: "" for name in web}})
    elif structure == "import_levels":
        # The same imports; only their levels pass 256, so each is an int of its own rather than
        # a shared small one.
        _files(with_it, {f"m{i:02}.py": "".join(f"from {'.' * 300}m{n} import x\n" for n in range(200)) for i in range(30)})
        _files(without, {f"m{i:02}.py": "".join(f"from .m{n} import x\n" for n in range(200)) for i in range(30)})
    elif structure == "line_numbers":
        # One client a file, on a line past 256 or on line 1: an int of its own, or a shared one.
        _files(with_it, {f"c{n:04}.py": "\n" * 300 + "OpenAI()\n" for n in range(2_000)})
        _files(without, {f"c{n:04}.py": "OpenAI()\n" + "\n" * 300 for n in range(2_000)})
    else:
        _files(with_it, {f"c{n:04}.py": "OpenAI()\n" for n in range(5_000)})
        _files(without, {f"c{n:04}.py": "x = 1\n" for n in range(5_000)})


@pytest.mark.parametrize("structure", list(KEPT))
def test_each_thing_kept_is_charged_at_least_what_it_holds(tmp_path: Path, structure: str) -> None:
    _kept_pair(tmp_path / "with", tmp_path / "without", structure)

    a, b = _measure(tmp_path / "with"), _measure(tmp_path / "without")

    if KEPT[structure] == "join":
        # Charged at the walk for every file, whether the join reaches it or not, so the
        # repository with the thing is checked on its own.
        assert a["join_rise"] - b["join_rise"] > 0, (a, b)
        assert a["join_rise"] <= a["join_charged"], a
    else:
        measure = KEPT[structure]
        assert a["charged"] - b["charged"] >= a[measure] - b[measure] > 0, (a, b)


def _all_names(walk: scan_walk._Walk, subfolder: str) -> list[str]:
    """What today's code built: every distinct name under the row's folder, sorted."""
    return sorted({name for path, facts in walk.facts.items() if scan_walk._under(path, subfolder) for name in facts.env})


@pytest.mark.parametrize("names", [0, 30, 49, 300])
def test_a_rows_setting_names_are_its_first_fifty(tmp_path: Path, names: int) -> None:
    _files(tmp_path, {"bot.py": "from openai import OpenAI\nOpenAI()\n"})
    for i in range(20 if names else 0):
        reads = "".join(f"os.getenv('K{(i * 37 + n) % names:04}')\n" for n in range(40))
        _files(tmp_path, {f"lib/m{i:02}.py": "import os\n" + reads})
    # Every SDK name, and 100 other names a template adds nothing for.
    template = sorted(SDK_NAMES) + [f"T{n:03}" for n in range(100)]
    _files(tmp_path, {".env.example": "".join(f"{name}=\n" for name in template)})
    walk = scan_walk._Walk(tmp_path, deadline=FOREVER, clock=lambda: 0.0)
    walk.run()
    full = _all_names(walk, "")
    sdk = sorted(SDK_NAMES - set(full))
    listed = [*full, *sdk]
    first = [name for name in listed if name != "OPENAI_API_KEY"][
        : scan_walk.ENV_NAMES_KEPT - 1
    ]
    expected = tuple(
        name for name in listed if name in first or name == "OPENAI_API_KEY"
    )

    row = _agent(walk.result(upload=False), "bot.py")
    described = describe_entry(tmp_path, "bot.py", "", deadline=FOREVER)

    assert len(full) == names
    assert row.env_names == expected
    assert described is not None and described.env_names == expected
    if names == 0:
        # With no code names, a template fills at most the 47 SDK names, sorted.
        assert row.env_names == tuple(sorted(SDK_NAMES))
    if names == 49:
        # The key the client reads for itself fills the 50th place, ahead of a template's names.
        assert len(row.env_names) == scan_walk.ENV_NAMES_KEPT
        assert row.env_names[-1] == "OPENAI_API_KEY"
    assert scan_walk.ENV_NAMES_KEPT == 50
    from fi.alk.harness import scan_document

    assert scan_document.ENV_NAMES_KEPT is scan_walk.ENV_NAMES_KEPT


def test_a_hazard_look_gives_up_past_its_listed_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _files(tmp_path, {"a/agent.py": "", "b/agent.py": ""})
    # Beside a and b, so the root's own listing passes the bound before either agent.py is
    # seen, whatever order the file system lists folders in.
    for index in range(40):
        (tmp_path / f"folder_{index:02}_{'v' * 40}").mkdir()
    assert scan_walk.build_hazard(tmp_path, "") == "agent_py"

    monkeypatch.setattr(scan_walk, "_HAZARD_PATH_BYTES", 500)

    assert scan_walk.build_hazard(tmp_path, "") == ""


@pytest.mark.parametrize(
    ("weak", "stronger", "listed"),
    [
        ("examples/client.py", "examples/graph.py", False),
        ("app/client.py", "examples/graph.py", True),
        ("app/client.py", "app/graph.py", False),
    ],
    ids=["side_beside_side", "own_beside_side_only", "own_beside_own"],
)
def test_a_side_candidate_never_decides_for_one_outside_side_folders(
    tmp_path: Path, weak: str, stronger: str, listed: bool
) -> None:
    _files(tmp_path, {"pyproject.toml": "", weak: "from openai import OpenAI\nOpenAI()\n", stronger: GRAPH})

    assert (weak in _entries(_walk(tmp_path))) is listed


def test_the_join_is_linear_in_its_candidates(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _files(tmp_path, {"pyproject.toml": "", **{f"c{n:04}.py": "OpenAI()\n" for n in range(2_000)}})
    _files(tmp_path, {f"lib/m{n:04}.py": "" for n in range(2_000)})
    walk = scan_walk._Walk(tmp_path, deadline=FOREVER, clock=lambda: 0.0)
    walk.run()
    project_of = scan_walk._Walk._project_of
    side_checks = scan_walk._is_side_path
    counted = {"project_of": 0, "side": 0}

    def counting_project_of(self: object, path: str) -> str:
        counted["project_of"] += 1
        return project_of(self, path)  # type: ignore[arg-type]

    def counting_side(path: str) -> bool:
        counted["side"] += 1
        return side_checks(path)

    monkeypatch.setattr(scan_walk._Walk, "_project_of", counting_project_of)
    monkeypatch.setattr(scan_walk, "_is_side_path", counting_side)
    result = walk.result(upload=False)

    assert len(result.agents) == 50
    # Today's loops asked for each candidate's project once per other candidate, and walked
    # every kept file once per row: millions here.
    assert counted["project_of"] <= 3 * 2_000
    assert counted["side"] <= 10 * 4_000


def test_a_folder_and_its_ancestors_are_looked_at_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # 150 levels: macOS paths stop at 1,024 characters.
    deep = "/".join(f"d{depth}" for depth in range(150))
    _files(tmp_path, {f"{deep}/m{n:03}.py": f"import m{(n + 1) % 300:03}\n" for n in range(300)})
    file_in = scan_walk._Projects.file_in
    looks: list[str] = []

    def counting(self: object, folder: str) -> str | None:
        looks.append(folder)
        return file_in(self, folder)  # type: ignore[arg-type]

    monkeypatch.setattr(scan_walk._Projects, "file_in", counting)
    _walk(tmp_path)

    # 151 folders, the root included; a look a file at a time would be 300 times as many.
    assert len(looks) <= 2 * 151
    assert len(set(looks)) == 151


def test_the_capped_reader_counts_in_the_order_the_stop_points_need(tmp_path: Path) -> None:
    for name, size in (("a", 6), ("b", 6), ("big", scan_walk._FILE_BYTES + 1)):
        (tmp_path / name).write_bytes(b"x" * size)
    missing = str(tmp_path / "missing")

    by_files = scan_walk._CappedReader(files=2, total_bytes=10**9)
    assert by_files.read(str(tmp_path / "a")) == b"x" * 6
    with pytest.raises(FileNotFoundError):
        by_files.read(missing)
    assert by_files.files_read == 1  # a file that can't be read isn't counted
    by_files.read(str(tmp_path / "b"))
    with pytest.raises(scan_walk._CapReached):
        by_files.read(missing)  # the count is checked before reading

    by_bytes = scan_walk._CappedReader(files=None, total_bytes=10)
    by_bytes.read(str(tmp_path / "a"))
    with pytest.raises(scan_walk._CapReached):
        by_bytes.read(str(tmp_path / "b"))  # read and counted, then past the bytes
    assert (by_bytes.files_read, by_bytes.bytes_read) == (2, 12)

    by_size = scan_walk._CappedReader(files=None, total_bytes=10**9)
    with pytest.raises(scan_walk._Unread):
        by_size.read(str(tmp_path / "big"))
    assert by_size.files_read == 1

    by_held = scan_walk._CappedReader(files=None, total_bytes=10**9, held=10)
    by_held.charge(10)
    with pytest.raises(scan_walk._CapReached):
        by_held.charge(1)
    scan_walk._CappedReader(files=None, total_bytes=10**9).charge(10**12)  # no budget: never
    assert not issubclass(scan_walk._CapReached, scan_walk._FILE_ERRORS)


def test_the_walk_and_the_description_read_through_the_one_capped_reader(tmp_path: Path) -> None:
    walk = scan_walk._Walk(tmp_path, deadline=FOREVER, clock=lambda: 0.0)
    description = scan_walk._Description(os.fspath(tmp_path), "bot.py", "", deadline=FOREVER, clock=lambda: 0.0)

    assert isinstance(walk.reader, scan_walk._CappedReader)
    assert isinstance(description.reader, scan_walk._CappedReader)
    for reading in (scan_walk._Walk, scan_walk._Description):
        assert "_read_file(" not in inspect.getsource(reading), reading.__name__


@pytest.mark.parametrize("where", ["template", "source"])
def test_the_descriptions_cap_stops_it_partial_at_either_read_site(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, where: str
) -> None:
    _files(tmp_path, {"app/bot.py": CLIENT, "app/tool.py": "x = 1\n"})
    if where == "template":
        # The cap is checked before each read: here before the first template is looked at.
        _files(tmp_path, {"app/.env.example": "A=1\n"})
        monkeypatch.setattr(scan_walk, "_DESCRIBE_FILES", 0)
    else:
        # No template is there, so the first read counted is bot.py; tool.py is past the cap.
        monkeypatch.setattr(scan_walk, "_DESCRIBE_FILES", 1)
    # Past the cap the description reads nothing more: these come after it.
    _files(tmp_path, {f"app/prompts/prompt_{n}.md": "Be brief.\n" for n in range(7)})

    with caplog.at_level("WARNING", logger=scan_walk.logger.name):
        candidate = describe_entry(tmp_path, "app/bot.py", "app", deadline=FOREVER)

    assert candidate is not None and candidate.partial is True
    assert not candidate.prompt_files
    assert "agent description stopped" not in caplog.text


def test_a_rows_pass_over_many_files_watches_the_clock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One row's pass over the kept files checks the clock as it goes, so a huge tree of files
    that import nothing ends as a clock stop, never past the helper's hard stop."""
    _files(tmp_path, {"bot.py": "from openai import OpenAI\nOpenAI()\n"})
    for folder in range(50):
        package = tmp_path / f"p{folder:02}"
        package.mkdir()
        for index in range(200):
            (package / f"m{index:03}.py").touch()
    now = [0.0]
    side_checks = scan_walk._is_side_path
    seen = [0]

    def counting(path: str) -> bool:
        seen[0] += 1
        if seen[0] == 5_000:
            now[0] = 10_000.0  # past the result's deadline, mid-pass
        return side_checks(path)

    walk = scan_walk._Walk(tmp_path, deadline=100.0, clock=lambda: now[0])
    walk.run()
    assert walk.stopped == ""
    monkeypatch.setattr(scan_walk, "_is_side_path", counting)

    with pytest.raises(scan_walk._ResultOutOfTime):
        walk.result(upload=False)


def test_a_project_lookup_is_charged_at_least_what_it_keeps(tmp_path: Path) -> None:
    """Each folder the lookup keeps, with its link to its nearest project, measured on the
    lookup alone: the walk also charges these folders as ones to enter, which would hide it."""
    folders = ["/".join(f"c{c}d{d}" for d in range(60)) for c in range(30)]
    for folder in folders:
        (tmp_path / folder).mkdir(parents=True)
    (tmp_path / "pyproject.toml").touch()
    charged = [0]

    def charge(size: int) -> None:
        charged[0] += size

    projects = scan_walk._Projects(os.fspath(tmp_path), scan_walk._PROJECT_FILES, charge)
    gc.collect()
    tracemalloc.start()
    try:
        for folder in folders:
            projects.nearest(folder)
        gc.collect()
        kept = _rounded_live()
    finally:
        tracemalloc.stop()

    assert projects.nearest(folders[0]) == ""
    assert kept <= charged[0]


def test_the_first_names_hold_no_more_than_fifty_and_stop_early() -> None:
    names = [f"N{n:04}" for n in range(300)]
    taken: list[str] = []

    def group(start: int) -> Iterator[str]:
        for name in names[start:]:
            taken.append(name)
            yield name

    first = scan_walk._first_names([group(100), group(0), group(250)])

    assert first == names[:50]
    # Each group stops at its first name past the last of 50 kept: the first fills to 50 and
    # stops at its 51st, the second replaces them all and stops at its 51st, and the third's
    # first name is already past.
    assert len(taken) == 51 + 51 + 1


def test_a_rows_names_leave_out_a_deeper_listed_folder_and_a_sibling_with_the_same_start(
    tmp_path: Path,
) -> None:
    _files(
        tmp_path,
        {
            "bot.py": GRAPH + "import os\nos.getenv('ROOT_KEY')\n",
            "app/pyproject.toml": "",
            "app/agent.py": GRAPH + "import os\nos.getenv('APP_KEY')\n",
            # Not under app/, though its name starts the same way.
            "app2/helper.py": "import os\nos.getenv('APP2_KEY')\n",
            "plugins/x/pyproject.toml": "",
            "plugins/x/agent.py": GRAPH + "import os\nos.getenv('PLUGIN_KEY')\n",
        },
    )

    result = _walk(tmp_path)
    by_folder = {agent.subfolder: set(agent.env_names) for agent in result.agents}

    assert by_folder == {
        "": {"ROOT_KEY", "APP2_KEY"},
        "app": {"APP_KEY"},
        "plugins/x": {"PLUGIN_KEY"},
    }


def test_the_estimate_rounds_each_object_up_to_its_block() -> None:
    """The estimate's sizes are 3.12's, each rounded as the allocator rounds it. The whole-walk
    comparison has margins beside the rounding, so the rounding is held here on its own."""
    import sys

    for size in range(1, 4_097):
        assert scan_walk._block(size) >= _allocated(size), size
    for name in ("", "a", "abcdefgh", "x" * 255, "変数", "модуль", "\U0001d400" * 3):
        assert scan_walk._text(name) >= _allocated(sys.getsizeof(name)), name
    for items in range(0, 210):
        assert scan_walk._tuple(items) >= _allocated(sys.getsizeof(tuple(range(items)))), items


@pytest.mark.parametrize("structure", ["pending_folders", "prompt_paths"])
def test_a_charge_made_outside_one_files_read_stops_the_walk_at_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, structure: str
) -> None:
    """A folder's listing and a prompt path are charged outside any one file's read, so only the
    walk's own catch turns their cap into `limit`: the walk keeps the row it found and never
    raises out of `walk_repo`."""
    _files(tmp_path, {"bot.py": CLIENT})
    (tmp_path / "z").mkdir()
    before = scan_walk._Walk(tmp_path, deadline=FOREVER, clock=lambda: 0.0)
    before.run()
    for index in range(300):
        if structure == "pending_folders":
            (tmp_path / "z" / f"s{index:03}_{'w' * 30}").mkdir()
        else:
            (tmp_path / "z" / f"prompt_{index:03}.txt").touch()
    monkeypatch.setattr(scan_walk, "_MAX_HELD", before.reader.held + 1_024)

    result = _walk(tmp_path)

    assert result.stopped == "limit"
    assert _entries(result) == ["bot.py"]


def test_a_descriptions_byte_cap_marks_it_partial(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _files(tmp_path, {"app/bot.py": CLIENT, "app/tool.py": "x = 1\n" * 50})
    whole = describe_entry(tmp_path, "app/bot.py", "app", deadline=FOREVER)
    monkeypatch.setattr(scan_walk, "_DESCRIBE_BYTES", len(CLIENT) + 10)

    capped = describe_entry(tmp_path, "app/bot.py", "app", deadline=FOREVER)

    assert whole is not None and whole.partial is False
    assert capped is not None and capped.partial is True


def test_a_project_lookup_charges_each_folder_and_each_link_it_keeps(tmp_path: Path) -> None:
    """Every folder looked at is charged once for its entry, and every link to a nearest project
    once more; the first look at a deep folder keeps a link for each ancestor, so a file below
    one of them is answered from the links."""
    deep = "/".join(f"d{depth}" for depth in range(40))
    (tmp_path / deep).mkdir(parents=True)
    (tmp_path / "d0" / "d1" / "pyproject.toml").touch()
    charges: list[int] = []
    projects = scan_walk._Projects(os.fspath(tmp_path), scan_walk._PROJECT_FILES, charges.append)

    assert projects.nearest(deep) == "d0/d1"

    ancestors = [deep.rsplit("/", cut)[0] for cut in range(1, 40)] + [""]
    assert set(projects._nearest) == {deep, *ancestors}
    assert sum(charges) == sum(scan_walk._ENTRY + scan_walk._text(folder) for folder in projects._file) + (
        scan_walk._ENTRY * len(projects._nearest)
    )
    looked = len(charges)
    assert projects.nearest(ancestors[10]) == "d0/d1"
    assert len(charges) == looked


def test_a_hazard_look_counts_each_listed_folder_by_its_full_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _files(tmp_path, {"a/agent.py": "", "b/agent.py": ""})
    names = [f"folder_{index:02}" for index in range(40)]
    for name in names:
        (tmp_path / name).mkdir()
    # Above the names alone, below the names with the folder they sit in: the root's listing alone
    # passes it, before either agent.py is found.
    monkeypatch.setattr(scan_walk, "_HAZARD_PATH_BYTES", sum(len(name) + 1 for name in [*names, "a", "b"]) + 100)

    assert scan_walk.build_hazard(tmp_path, "") == ""


def test_the_file_whose_charge_crosses_the_budget_is_kept_nowhere(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _files(tmp_path, {"a.py": GRAPH, "b.py": GRAPH, "c.py": GRAPH})
    whole = scan_walk._Walk(tmp_path, deadline=FOREVER, clock=lambda: 0.0)
    whole.run()
    # One byte short of the whole walk's charge: the last file's charge crosses it.
    monkeypatch.setattr(scan_walk, "_MAX_HELD", whole.reader.held - 1)

    walk = scan_walk._Walk(tmp_path, deadline=FOREVER, clock=lambda: 0.0)
    walk.run()
    result = _walk(tmp_path)

    assert walk.stopped == "limit"
    assert len(walk.facts) == len(walk._keys) == 2
    assert result.stopped == "limit" and len(_entries(result)) == 2


def test_an_import_inside_an_inner_project_resolves_at_an_outer_projects_root(tmp_path: Path) -> None:
    """The places an import is looked for are every project at or above the file, nearest
    first, then the repository's root: here the helper is found at the outer project's root, so
    it joins the graph's agent rather than standing as one of its own."""
    _files(
        tmp_path,
        {
            "svc/pyproject.toml": "",
            "svc/a/pyproject.toml": "",
            "svc/a/graph.py": GRAPH + "from helpers.llm import ask\n",
            "svc/helpers/llm.py": CLIENT + "def ask():\n    pass\n",
        },
    )

    assert _entries(_walk(tmp_path)) == ["svc/a/graph.py"]


def test_a_cap_reached_while_joining_ends_as_limit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _files(tmp_path, {"bot.py": CLIENT})

    def charging(self: object, **kwargs: object) -> object:
        raise scan_walk._CapReached()

    monkeypatch.setattr(scan_walk._Walk, "result", charging)

    assert _walk(tmp_path).stopped == "limit"


def _three_routes(
    source: Path, entry: str, subfolder: str
) -> dict[str, tuple[str, ...]]:
    """A row's setting names on the walk, the description and an upload."""
    described = describe_entry(source, entry, subfolder, deadline=FOREVER)
    assert described is not None
    return {
        "walk": _agent(_walk(source), entry).env_names,
        "description": described.env_names,
        "upload": _agent(_walk(source, upload=True), entry).env_names,
    }


def test_a_template_adds_only_sdk_names(tmp_path: Path) -> None:
    _write(
        tmp_path,
        {
            "bot.py": CLIENT
            + "import os\nos.getenv('OPENAI_API_KEY')\nos.getenv('CODE_ONLY')\n",
            ".env.example": "OPENAI_API_KEY=\nANTHROPIC_API_KEY=\nexport GROQ_API_KEY=1\n"
            "TEMPLATE_ONLY=sk-fake-000\n",
        },
    )

    found = _three_routes(tmp_path, "bot.py", "")

    # The code's names first, `OPENAI_API_KEY` among them once; then the template's SDK names.
    expected = ("CODE_ONLY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GROQ_API_KEY")
    assert found == {"walk": expected, "description": expected, "upload": expected}


# Shapes in which a template's value spans lines or hides a line break. `{value}` is where the
# value's made-up lines go, each shaped like a setting, so a reader that takes one for a setting
# gives a name.
VALUE_SHAPES = {
    "open_quote": 'KEY="first\n{value}\n',
    "key_block": "PEM=-----BEGIN PRIVATE KEY-----\n{value}\n-----END PRIVATE KEY-----\n",
    "wrapped_key": f"KEY={FAKE_KEY_LINE}\n{{value}}\n",
    "heredoc": "KEY=<<EOF\n{value}\nEOF\n",
    "name_value_inside_a_value": 'KEY="a\n{value}\n"\n',
    **{
        f"{label}_at_a_line_end": f"KEY=fake{character}\n{{value}}\n"
        for label, character in [
            ("nul", "\x00"),
            ("cr", "\r"),
            ("bom", "\ufeff"),
            ("vt", "\x0b"),
            ("ff", "\x0c"),
            ("line_separator", "\u2028"),
        ]
    },
}
# Latin-1 can't hold a BOM or U+2028 written as text: those shapes use the other three.
VALUE_ENCODINGS = {
    "utf8": lambda text: text.encode("utf-8"),
    "utf8_bom": lambda text: b"\xef\xbb\xbf" + text.encode("utf-8"),
    "utf16_bom": lambda text: b"\xff\xfe" + text.encode("utf-16-le"),
    "latin1": lambda text: text.encode("latin-1"),
}
NOT_LATIN1 = frozenset({"bom_at_a_line_end", "line_separator_at_a_line_end"})
CODE_READING = CLIENT + "import os\nos.getenv('CODE_KEY')\n"
NONE_ON_ANY_ROUTE: dict[str, list[int]] = {"walk": [], "description": [], "upload": []}


def _value_template(shape: str, value: str = "LEAK_ONE=fake\nLEAK_TWO=") -> str:
    # `CITY` holds a `ü`, so Latin-1 bytes aren't UTF-8; SDK names before and after the value.
    body = VALUE_SHAPES[shape].replace("{value}", value)
    return f"OPENAI_API_KEY=\nCITY=Zürich\n{body}GROQ_API_KEY=\n"


def _never_a_value(found: dict[str, tuple[str, ...]]) -> dict[str, list[int]]:
    """Per route, the lengths of the names neither the code nor the SDK list gives. Lengths
    only, so a failure never prints a piece of a value."""
    return {
        route: sorted(
            len(name) for name in names if name != "CODE_KEY" and name not in SDK_NAMES
        )
        for route, names in found.items()
    }


@pytest.mark.parametrize(
    ("shape", "encoding"),
    [
        (shape, encoding)
        for shape in VALUE_SHAPES
        for encoding in VALUE_ENCODINGS
        if encoding != "latin1" or shape not in NOT_LATIN1
    ],
)
def test_a_template_value_never_becomes_a_name(
    tmp_path: Path, shape: str, encoding: str
) -> None:
    data = VALUE_ENCODINGS[encoding](_value_template(shape))
    _write(tmp_path, {"bot.py": CODE_READING})
    (tmp_path / ".env.example").write_bytes(data)

    found = _three_routes(tmp_path, "bot.py", "")

    assert _never_a_value(found) == NONE_ON_ANY_ROUTE
    assert found["walk"][0] == "CODE_KEY"
    # The template was read: the SDK name on the line before the value reaches every route.
    assert all("OPENAI_API_KEY" in names for names in found.values())


def test_a_template_value_never_becomes_a_name_in_random_values(tmp_path: Path) -> None:
    # The cases above stay live: the reader alone takes some value line for a setting.
    leaked = [
        shape
        for shape in VALUE_SHAPES
        if any(
            name.startswith("LEAK_")
            for name in scan_walk._template_names(
                _value_template(shape).encode("utf-8")
            )
        )
    ]
    assert leaked
    rng = random.Random(9048)
    letters = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_"
    for index in range(200):
        shape = rng.choice(sorted(VALUE_SHAPES))
        encodings = sorted(VALUE_ENCODINGS)
        encoding = rng.choice(
            [e for e in encodings if e != "latin1" or shape not in NOT_LATIN1]
        )
        # A made-up value wrapped over lines, each line shaped like a setting.
        value = "\n".join(
            "".join(rng.choice(letters) for _ in range(rng.randint(1, 40)))
            + rng.choice(["=", "==", "=fake", ""])
            for _ in range(rng.randint(1, 6))
        )
        source = tmp_path / str(index)
        _write(source, {"bot.py": CODE_READING})
        (source / ".env.example").write_bytes(
            VALUE_ENCODINGS[encoding](_value_template(shape, value))
        )

        found = _three_routes(source, "bot.py", "")

        assert _never_a_value(found) == NONE_ON_ANY_ROUTE, index


def test_a_value_line_that_spells_an_sdk_name_adds_it(tmp_path: Path) -> None:
    template = "KEY=<<EOF\nHF_TOKEN=x\nNOT_SDK=y\nEOF\n"
    _write(tmp_path, {"bot.py": KEYED_CLIENT, ".env.example": template})

    found = _three_routes(tmp_path, "bot.py", "")

    # The reader takes both body lines for settings; only the SDK name reaches the row.
    assert {"HF_TOKEN", "NOT_SDK"} <= scan_walk._template_names(
        template.encode("utf-8")
    )
    assert found == {
        "walk": ("HF_TOKEN",),
        "description": ("HF_TOKEN",),
        "upload": ("HF_TOKEN",),
    }


def test_a_template_name_matches_exactly(tmp_path: Path) -> None:
    alone = tmp_path / "alone"
    _write(
        alone,
        {"bot.py": KEYED_CLIENT, ".env.example": "openai_api_key=\nOpenAI_Api_Key=\n"},
    )
    beside = tmp_path / "beside"
    _write(
        beside,
        {
            "bot.py": CLIENT + "import os\nos.getenv('OPENAI_API_KEY')\n",
            ".env.example": "openai_api_key=\n",
        },
    )

    routes = ("walk", "description", "upload")
    assert _three_routes(alone, "bot.py", "") == dict.fromkeys(routes, ())
    assert _three_routes(beside, "bot.py", "") == dict.fromkeys(
        routes, ("OPENAI_API_KEY",)
    )


def test_a_shared_module_does_not_vouch_for_a_template_name(tmp_path: Path) -> None:
    agent = CLIENT + "from common.config import settings\n"
    _write(
        tmp_path,
        {
            "agents/support/pyproject.toml": "",
            "agents/support/agent.py": agent,
            "agents/sales/pyproject.toml": "",
            "agents/sales/agent.py": agent,
            "common/__init__.py": "",
            "common/config.py": "import os\nsettings = (\n    os.getenv('DATABASE_URL'),\n"
            "    os.environ.get('SLACK_BOT_TOKEN'),\n    os.environ['ZENDESK_API_TOKEN'],\n)\n",
            ".env.example": "DATABASE_URL=\nSLACK_BOT_TOKEN=\nZENDESK_API_TOKEN=\n"
            "OPENAI_API_KEY=\n",
        },
    )

    walked = _walk(tmp_path)
    uploaded = _walk(tmp_path, upload=True)

    # Only the row's own files vouch for a template name; an upload's own files are the root's.
    for entry in ("agents/sales/agent.py", "agents/support/agent.py"):
        row = _agent(walked, entry)
        described = describe_entry(tmp_path, entry, row.subfolder, deadline=FOREVER)
        assert row.subfolder == entry.rsplit("/", 1)[0]
        assert described is not None
        assert (row.env_names, described.env_names) == (("OPENAI_API_KEY",),) * 2
    [upload] = uploaded.agents
    assert upload.env_names == (
        "DATABASE_URL",
        "SLACK_BOT_TOKEN",
        "ZENDESK_API_TOKEN",
        "OPENAI_API_KEY",
    )


def test_the_sdk_names() -> None:
    assert len(SDK_NAMES) == 48
    assert scan_walk._SDK_SETTINGS == SDK_NAMES


def test_no_sdk_name_is_one_the_runner_refuses() -> None:
    # The connect form shows these names to fill in; one the runner refuses as reserved would be
    # a field whose value fails every run.
    from fi.alk.harness.sandbox_server import _RUNNER_RESERVED_ENVIRONMENT

    assert not scan_walk._SDK_SETTINGS & _RUNNER_RESERVED_ENVIRONMENT
    # The runner refuses every ALK_ name as well, not only the exact set.
    assert not [name for name in scan_walk._SDK_SETTINGS if name.startswith("ALK_")]


def test_the_livekit_names_are_credentials_own() -> None:
    from fi.alk.harness.credentials import (
        _CONNECTOR_REQUIREMENTS,
        _LIVEKIT_PROVIDER_CREDENTIALS,
    )

    # Imported, not copied: a copy could drift from what credentials.py says an agent needs.
    assert scan_walk._CONNECTOR_REQUIREMENTS is _CONNECTOR_REQUIREMENTS
    assert scan_walk._LIVEKIT_PROVIDER_CREDENTIALS is _LIVEKIT_PROVIDER_CREDENTIALS
    livekit = set(_CONNECTOR_REQUIREMENTS["livekit"])
    livekit.update(name for names in _LIVEKIT_PROVIDER_CREDENTIALS.values() for name in names)
    assert livekit <= scan_walk._SDK_SETTINGS


def test_a_tracing_template_lists_no_platform_account_name(tmp_path: Path) -> None:
    source = tmp_path / "repo"
    _write(
        source,
        {
            "bot.py": CLIENT,
            ".env.example": (
                "FI_API_KEY=\nFI_SECRET_KEY=\nFI_BASE_URL=\nFI_PROJECT_NAME=\nOPENAI_API_KEY=\n"
            ),
        },
    )

    [agent] = _walk(source).agents
    assert agent.env_names == ("FI_PROJECT_NAME", "OPENAI_API_KEY")


def test_a_vertex_template_lists_the_enterprise_flag_and_base_urls(tmp_path: Path) -> None:
    # google-genai reads these for itself; without the flag the client runs in API-key mode.
    source = tmp_path / "repo"
    _write(
        source,
        {
            "agent.py": "from google import genai\ngenai.Client()\n",
            ".env.example": (
                "GOOGLE_GENAI_USE_ENTERPRISE=true\nGOOGLE_CLOUD_PROJECT=\nGOOGLE_CLOUD_LOCATION=\n"
                "GOOGLE_GEMINI_BASE_URL=\nGOOGLE_VERTEX_BASE_URL=\n"
            ),
        },
    )

    [agent] = _walk(source).agents
    assert set(agent.env_names) == {
        "GOOGLE_GENAI_USE_ENTERPRISE",
        "GOOGLE_CLOUD_PROJECT",
        "GOOGLE_CLOUD_LOCATION",
        "GOOGLE_GEMINI_BASE_URL",
        "GOOGLE_VERTEX_BASE_URL",
    }


def test_a_tavily_tool_template_lists_its_key(tmp_path: Path) -> None:
    # TavilySearch() reads its key for itself, so the code never names it.
    source = tmp_path / "repo"
    _write(
        source,
        {
            "agent.py": (
                "from langgraph.prebuilt import create_react_agent\n"
                "from langchain_anthropic import ChatAnthropic\n"
                "from langchain_tavily import TavilySearch\n"
                "graph = create_react_agent(ChatAnthropic(model='m'), [TavilySearch()])\n"
            ),
            ".env.example": "ANTHROPIC_API_KEY=\nTAVILY_API_KEY=\n",
        },
    )

    [agent] = _walk(source).agents
    assert set(agent.env_names) == {"ANTHROPIC_API_KEY", "TAVILY_API_KEY"}


def test_each_folder_is_charged_once_across_the_two_passes(tmp_path: Path) -> None:
    """The side pass walks the customer's own folders again; only the folders the first pass
    never entered (side folders, and folders below one) are charged there."""
    for index in range(40):
        (tmp_path / f"app{index:02}" / "inner").mkdir(parents=True)
        (tmp_path / "tests" / f"t{index:02}" / "deep").mkdir(parents=True)
        (tmp_path / f"app{index:02}" / "examples" / "e").mkdir(parents=True)
        (tmp_path / f"app{index:02}" / ".hidden" / "x").mkdir(parents=True)
    (tmp_path / ".github" / "workflows").mkdir(parents=True)
    charged: dict[str, int] = {"own": 0, "side": 0, "once": 0}

    def into(key: str):
        def charge(size: int) -> None:
            charged[key] += size

        return charge

    top = str(tmp_path)
    for _ in scan_walk._source_files(top, top, side=False, charge=into("own")):
        pass
    for _ in scan_walk._source_files(top, top, side=True, charge=into("side")):
        pass
    for _ in scan_walk._source_files(top, top, charge=into("once")):
        pass

    assert charged["own"] > 0 and charged["side"] > 0
    assert charged["own"] + charged["side"] == charged["once"], charged


def test_the_estimates_sizes_were_measured_on_the_hosted_kits_python() -> None:
    """The sizes are CPython 3.12's. On 3.14 a tuple's header is larger, so the estimate would be
    low there. This fails when the hosted image's kit venv moves to another
    Python, so the sizes are measured again before the bound is trusted."""
    dockerfile = (Path(__file__).resolve().parents[2] / "Dockerfile.hosted").read_text()
    major, minor = scan_walk._SIZES_MEASURED_ON
    made = [
        line
        for line in dockerfile.splitlines()
        if "/opt/alk-venv" in line and ("-m venv" in line or "uv venv" in line or "virtualenv" in line)
    ]
    assert len(made) == 1, made
    assert f"python{major}.{minor} -m venv /opt/alk-venv" in made[0], made
    assert made[0].count("-m venv") == 1, made


def test_a_memory_budget_stop_while_joining_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A held-budget stop during the join ends at `limit`, with its own cause in the log, not the
    edge budget's."""
    _files(tmp_path, {"bot.py": CLIENT})

    def reached(self, *, upload: bool):
        raise scan_walk._CapReached()

    monkeypatch.setattr(scan_walk._Walk, "result", reached)
    kept: list[int] = []
    real_empty = scan_walk._empty_result

    def empty(walk, stopped):
        kept.append(len(walk.facts))
        return real_empty(walk, stopped)

    monkeypatch.setattr(scan_walk, "_empty_result", empty)
    with caplog.at_level("WARNING", logger=scan_walk.logger.name):
        result = scan_walk.walk_repo(tmp_path, deadline=FOREVER, clock=lambda: 0.0)

    assert result.stopped == "limit"
    assert "passed its memory budget" in caplog.text
    assert "edge budget" not in caplog.text
    assert kept == [0]  # the facts are let go before the empty result is built


@pytest.mark.parametrize("shape", ["one_entry", "two_entries"])
def test_a_fan_out_join_is_charged_without_its_base(tmp_path: Path, shape: str) -> None:
    """110 hubs of leaves that each import one shared module, about 22,000 files: the join walks
    every leaf. One entry puts the import table just past its growth at 21,846 entries. Two
    entries are dearer still: the first fills that table, then the second's own search grows its
    seen set while the table stays full (about 59.5 bytes a file). What the join really holds is
    covered by the per-file charge alone, without `_JOIN_BASE`, and only with `_JOIN_PER_FILE`
    at 64: at 56 the two-entry shape fails. Leaves that import nothing share
    CPython's empty tuple, which would hide the per-file cost."""
    per_hub = 199 if shape == "one_entry" else 198
    hubs = {
        f"h{h:03}.py": "".join(f"import l{h:03}_{n:03}\n" for n in range(per_hub)) for h in range(110)
    }
    leaves = {f"l{h:03}_{n:03}.py": "import common\n" for h in range(110) for n in range(per_hub)}
    entries = {"a.py": "".join(f"import h{h:03}\n" for h in range(110)) + CLIENT}
    if shape == "two_entries":
        entries["b.py"] = "".join(f"import h{h:03}\n" for h in range(100)) + CLIENT
    _files(tmp_path, {**entries, "common.py": "x = 1\n", **hubs, **leaves})

    seen = _measure(tmp_path)

    assert seen["join_rise"] > 1_000_000, seen
    assert seen["join_rise"] <= seen["join_charged"] - scan_walk._JOIN_BASE, seen


@pytest.mark.parametrize("entries", ["folders", "files", "links"])
def test_a_wide_folder_is_charged_its_listing(tmp_path: Path, entries: str) -> None:
    """One folder of many entries: what `os.walk` holds for the folder it is in, its names, is
    charged once when the walk reaches it, before any name is filtered out (links to a folder are
    listed as folders and then left out), so the charge is never below the walk's peak."""
    target = tmp_path / "target"
    target.mkdir()
    wide = tmp_path / "wide"
    wide.mkdir()
    for index in range(80_000 if entries == "files" else 30_000):
        if entries == "folders":
            (wide / f"f{index:05}").mkdir()
        elif entries == "files":
            (wide / f"f{index:05}.txt").touch()
        else:
            (wide / f"f{index:05}").symlink_to(target)

    seen = _measure(tmp_path)

    assert seen["walk_peak"] <= seen["charged"], seen


# -- discovery accuracy: tests, side helpers, OS variables, implied keys, tool lists ----


def test_test_files_are_read_for_imports_but_never_agents(tmp_path: Path) -> None:
    _write(
        tmp_path,
        {
            "app/graph.py": GRAPH,
            "agents/agent.py": CLIENT,
            "agents/test_message_params.py": CLIENT,
            "computer_use/tests/test_loop_hosted.py": GRAPH
            + "from app.graph import graph\n",
            "computer_use/tests/helpers/fake_agent.py": GRAPH,
            "lib/test/fixture.py": CLIENT,
            "lib/loop_test.py": GRAPH,
            "conftest.py": GRAPH,
        },
    )
    walk = scan_walk._Walk(tmp_path, deadline=FOREVER, clock=lambda: 0.0)
    walk.run()

    result = walk.result(upload=False)

    assert sorted(_entries(result)) == ["agents/agent.py", "app/graph.py"]
    # Still read: what a test imports is known, it just never becomes a row.
    assert "computer_use/tests/test_loop_hosted.py" in walk.facts
    assert "agents/test_message_params.py" in walk.facts


def test_a_side_helper_that_only_calls_a_model_is_dropped_beside_any_agent_outside_them(
    tmp_path: Path,
) -> None:
    clients_only = tmp_path / "clients_only"
    _write(
        clients_only,
        {
            "pyproject.toml": "",
            # No framework agent anywhere: only a client outside side folders drops side helpers.
            "pkg/core.py": CLIENT,
            "examples/support_bot/prep_data.py": CLIENT,
            "examples/support_bot/data/query_docs/handler.py": CLIENT,
        },
    )
    with_framework_example = tmp_path / "with_framework_example"
    _write(
        with_framework_example,
        {
            "pyproject.toml": "",
            # Outside side folders, and only a client: still enough to drop the helpers,
            # while a stronger framework example in examples/ is kept.
            "pkg/core.py": CLIENT,
            "examples/support_bot/prep_data.py": CLIENT,
            "examples/support_bot/data/query_docs/handler.py": CLIENT,
            "examples/airline/evals/evals_util.py": CLIENT,
            "examples/airline/main.py": GRAPH,
        },
    )

    assert {agent.entry: agent.sign for agent in _walk(clients_only).agents} == {
        "pkg/core.py": "client",
    }
    assert {
        agent.entry: agent.sign for agent in _walk(with_framework_example).agents
    } == {
        "pkg/core.py": "client",
        "examples/airline/main.py": "framework",
    }


def test_a_side_helper_in_another_project_is_not_dropped_by_an_unrelated_project(
    tmp_path: Path,
) -> None:
    _write(
        tmp_path,
        {
            "app/pyproject.toml": "",
            "app/main.py": GRAPH,
            "other/pyproject.toml": "",
            "other/examples/chat.py": CLIENT,
        },
    )

    result = _walk(tmp_path)

    assert {agent.entry: agent.sign for agent in result.agents} == {
        "app/main.py": "framework",
        "other/examples/chat.py": "client",
    }


def test_an_examples_only_repository_still_lists_its_helpers(tmp_path: Path) -> None:
    _write(
        tmp_path,
        {
            # Plain code outside the side folders is no agent, so nothing outside them is found.
            "main.py": "def main():\n    return 1\n",
            "examples/chat/run.py": CLIENT,
            "examples/summary/run.py": "from anthropic import Anthropic\nAnthropic()\n",
        },
    )

    result = _walk(tmp_path)

    assert sorted(_entries(result)) == [
        "examples/chat/run.py",
        "examples/summary/run.py",
    ]
    assert all(agent.side and agent.sign == "client" for agent in result.agents)
    assert not result.candidate_outside_side


def test_operating_system_variables_are_never_setting_names(tmp_path: Path) -> None:
    python = tmp_path / "python"
    script = tmp_path / "script"
    _write(
        python,
        {
            "bot.py": GRAPH
            + "import os\n"
            + 'operator = os.environ.get("USER") or "operator"\n'
            + "home = os.getenv('HOME')\n"
            + "path = os.environ['PATH']\n"
            + "venv = os.getenv('VIRTUAL_ENV')\n"
            + "mode = os.getenv('POLICY_MODE')\n",
        },
    )
    _write(
        script,
        {
            "web/package.json": "{}\n",
            "web/agent.ts": "const s = process.env.SHELL;\nconst u = process.env.API_URL;\n",
        },
    )

    found = _three_routes(python, "bot.py", "")
    described = describe_entry(script, "web/agent.ts", "web", deadline=FOREVER)

    assert found == dict.fromkeys(("walk", "description", "upload"), ("POLICY_MODE",))
    assert described is not None and described.env_names == ("API_URL",)
    assert scan_walk._OS_ENVIRONMENT.isdisjoint(scan_walk._SDK_SETTINGS)


def test_app_setting_names_outside_os_list_are_kept(tmp_path: Path) -> None:
    _write(
        tmp_path,
        {
            "bot.py": GRAPH
            + "import os\n"
            + "os.getenv('USERNAME')\n"
            + "os.getenv('LANGUAGE')\n"
            + "os.getenv('HOSTNAME')\n"
            + "os.getenv('LANG')\n",
        },
    )

    found = _three_routes(tmp_path, "bot.py", "")

    assert found == dict.fromkeys(
        ("walk", "description", "upload"), ("HOSTNAME", "LANGUAGE", "USERNAME")
    )


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("from openai import OpenAI\nclient = OpenAI()\n", ("OPENAI_API_KEY",)),
        (
            "from openai import AsyncOpenAI\nAsyncOpenAI(\n    base_url=url,\n)\n",
            ("OPENAI_API_KEY",),
        ),
        ("from anthropic import Anthropic\nAnthropic()\n", ("ANTHROPIC_API_KEY",)),
        ("from mistralai import Mistral\nMistral()\n", ("MISTRAL_API_KEY",)),
        ("import cohere\ncohere.ClientV2()\n", ("CO_API_KEY",)),
        ("from groq import Groq\nGroq()\n", ("GROQ_API_KEY",)),
        (
            "from google import genai\ngenai.Client()\n",
            ("GEMINI_API_KEY", "GOOGLE_API_KEY"),
        ),
        ("from google import genai\ngenai.Client(vertexai=True, project=p)\n", ()),
        ("import litellm\nlitellm.completion(model=m)\n", ()),
        ("from openai import AzureOpenAI\nAzureOpenAI()\n", ()),
        (
            "from agents import Agent, Runner\nRunner.run_sync(Agent(name='a'), 'hi')\n",
            ("OPENAI_API_KEY",),
        ),
        (
            "from claude_agent_sdk import query\nquery(prompt='hi')\n",
            ("ANTHROPIC_API_KEY",),
        ),
        # An explicit key is the code's own name, and the SDK's is never added beside it.
        (
            "import os\nfrom openai import OpenAI\nOpenAI(api_key=os.environ['MY_OPENAI_KEY'])\n",
            ("MY_OPENAI_KEY",),
        ),
        (
            "import os\nfrom openai import OpenAI\nOpenAI(api_key=os.getenv('OPENAI_API_KEY'))\n",
            ("OPENAI_API_KEY",),
        ),
        # One client given its key and one not: the second still reads the SDK's.
        (
            "from openai import OpenAI\nOpenAI(api_key=key)\nOpenAI(timeout=wrap(30))\n",
            ("OPENAI_API_KEY",),
        ),
        (
            "from openai import OpenAI\nOpenAI(api_key=None)\n",
            ("OPENAI_API_KEY",),
        ),
        (
            "from openai import OpenAI\nOpenAI(api_key='')\n",
            ("OPENAI_API_KEY",),
        ),
        (
            "from google import genai\ngenai.Client(vertexai=False)\n",
            ("GEMINI_API_KEY", "GOOGLE_API_KEY"),
        ),
        (
            "from langchain_openai import ChatOpenAI\nChatOpenAI()\n",
            ("OPENAI_API_KEY",),
        ),
        (
            "from langchain_anthropic import ChatAnthropic\nChatAnthropic()\n",
            ("ANTHROPIC_API_KEY",),
        ),
        (
            "from langchain_openai import ChatOpenAI\nChatOpenAI(api_key=my_key)\n",
            (),
        ),
    ],
    ids=[
        "openai",
        "openai_over_lines",
        "anthropic",
        "mistral",
        "cohere",
        "groq",
        "google_genai",
        "google_genai_vertex",
        "litellm",
        "azure",
        "openai_agents",
        "claude_agent_sdk",
        "explicit_key",
        "explicit_sdk_name",
        "one_keyed_one_not",
        "none_api_key",
        "empty_api_key",
        "google_genai_vertex_false",
        "langchain_chat_openai",
        "langchain_chat_anthropic",
        "langchain_chat_openai_keyed",
    ],
)
def test_a_client_or_framework_adds_the_key_it_reads_for_itself(
    tmp_path: Path, code: str, expected: tuple[str, ...]
) -> None:
    _write(tmp_path, {"bot.py": code})

    found = _three_routes(tmp_path, "bot.py", "")

    assert found == dict.fromkeys(("walk", "description", "upload"), expected)


def test_an_implied_key_a_template_also_lists_is_listed_once(tmp_path: Path) -> None:
    _write(
        tmp_path,
        {
            "bot.py": CLIENT + "import os\nos.getenv('APP_MODE')\n",
            ".env.example": "OPENAI_API_KEY=\nANTHROPIC_API_KEY=\n",
        },
    )

    found = _three_routes(tmp_path, "bot.py", "")

    expected = ("APP_MODE", "ANTHROPIC_API_KEY", "OPENAI_API_KEY")
    assert found == dict.fromkeys(("walk", "description", "upload"), expected)


def test_a_vertex_flag_in_the_code_drops_the_google_keys(tmp_path: Path) -> None:
    _write(
        tmp_path,
        {
            "bot.py": "import os\nfrom google import genai\n"
            "os.getenv('GOOGLE_GENAI_USE_VERTEXAI')\ngenai.Client()\n"
        },
    )

    [agent] = _walk(tmp_path).agents

    assert agent.env_names == ("GOOGLE_GENAI_USE_VERTEXAI",)


def test_a_false_vertex_flag_in_a_template_still_asks_for_google_keys(
    tmp_path: Path,
) -> None:
    false_dir = tmp_path / "false_flag"
    true_dir = tmp_path / "true_flag"
    client = "from google import genai\ngenai.Client()\n"
    _write(
        false_dir,
        {
            "bot.py": client,
            ".env.example": "GOOGLE_GENAI_USE_VERTEXAI=false\n",
        },
    )
    _write(
        true_dir,
        {
            "bot.py": client,
            ".env.example": "GOOGLE_GENAI_USE_VERTEXAI=true\n",
        },
    )

    [false_agent] = _walk(false_dir).agents
    [true_agent] = _walk(true_dir).agents

    assert set(false_agent.env_names) == {
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
    }
    assert set(true_agent.env_names) == {"GOOGLE_GENAI_USE_VERTEXAI"}


def test_tools_listed_by_name_are_counted_once_beside_decorated_ones(
    tmp_path: Path,
) -> None:
    react = tmp_path / "react"
    _write(
        react,
        {
            "tools.py": "async def search(query):\n    return query\n\n\nTOOLS = [search]\n",
            "graph.py": GRAPH + "from tools import TOOLS\nbuilder = ToolNode(TOOLS)\n",
        },
    )
    mixed = tmp_path / "mixed"
    _write(
        mixed,
        {
            "graph.py": GRAPH
            + "@tool\ndef search(query): ...\n"
            + "@function_tool\nasync def lookup(key): ...\n"
            + "TOOLS = [search, lookup, fetch]\n"
            + "agent = create_react_agent(model, tools=[search, fetch, other.fn, make(), None])\n",
            "agent.py": "from graph import agent\n"
            + "tools = (search,)\n"
            + "a, b = first, second\n"
            + "def build():\n    tools = [inner]\n    return tools\n",
        },
    )

    assert [agent.tools for agent in _walk(react).agents] == [1]
    # search, lookup and fetch: each once, across the decorator, both lists and both files.
    assert [agent.tools for agent in _walk(mixed).agents] == [3]
    described = describe_entry(mixed, "graph.py", "", deadline=FOREVER)
    assert described is not None and described.tools == 3


@pytest.mark.parametrize(
    "root_pyproject",
    [
        '[tool.pyright]\nvenvPath = "computer-use-demo"\nvenv = ".venv"\n',
        "[tool.ruff]\nline-length = 100\n\n[tool.pytest.ini_options]\ntestpaths = ['tests']\n",
        '[tool.uv.workspace]\nmembers = ["other-agent"]\n\n[dependency-groups]\ndev = ["ruff"]\n',
    ],
    ids=["pyright", "ruff_and_pytest", "uv_workspace"],
)
def test_a_tool_only_root_pyproject_does_not_pull_a_subfolder_agent_to_the_root(
    tmp_path: Path, root_pyproject: str
) -> None:
    """A repo-root pyproject.toml with only tool or workspace settings (no [project],
    [build-system], or packaging backend) is not a project manifest: a subfolder agent with no
    project file of its own stays in its folder instead of claiming the repo root and sweeping up
    unrelated subprojects' env vars."""
    _write(
        tmp_path,
        {
            "pyproject.toml": root_pyproject,
            "agents/agent.py": (
                "import os\nfrom anthropic import Anthropic\n"
                "Anthropic()\nos.getenv('AGENTS_KEY')\n"
            ),
            "other-agent/requirements.txt": "anthropic\n",
            "other-agent/agent.py": "from anthropic import Anthropic\nAnthropic()\n",
            "managed/storage/on_work.py": (
                "import os\n"
                "os.environ['STORAGE_DISK']\n"
                "os.environ.get('FILINGS_FROM')\n"
                "os.getenv('FILINGS_USER_AGENT')\n"
            ),
        },
    )

    result = _walk(tmp_path)

    agents_row = _agent(result, "agents/agent.py")
    assert agents_row.subfolder == "agents"
    assert agents_row.env_names == ("AGENTS_KEY", "ANTHROPIC_API_KEY")
    assert all(kind != "project pyproject.toml" for kind, _, _ in agents_row.evidence)
    assert _agent(result, "other-agent/agent.py").subfolder == "other-agent"


def test_a_tool_only_pyproject_is_not_a_project_with_tomli(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without the standard library's TOML reader, as on Python 3.10, the shared reader falls
    back to tomli: a tool-only pyproject.toml is still not a project and a [project] one is."""
    import types
    from importlib import reload

    from fi.alk.harness import _toml

    try:
        import tomli
    except ModuleNotFoundError:  # Python 3.11+: a stand-in backed by the stdlib reader
        import tomllib as stdlib_tomllib

        tomli = types.ModuleType("tomli")
        tomli.loads = stdlib_tomllib.loads
        tomli.TOMLDecodeError = stdlib_tomllib.TOMLDecodeError
    monkeypatch.setitem(sys.modules, "tomllib", None)
    monkeypatch.setitem(sys.modules, "tomli", tomli)
    monkeypatch.delattr(_toml, "tomllib")
    reload(_toml)

    assert _toml.tomllib is tomli
    assert not scan_walk._is_project_pyproject(b"[tool.ruff]\nline-length = 100\n")
    assert scan_walk._is_project_pyproject(b'[project]\nname = "demo"\n')


def test_a_tool_only_pyproject_falls_through_to_requirements_in_the_same_folder(
    tmp_path: Path,
) -> None:
    _write(
        tmp_path,
        {
            "svc/pyproject.toml": "[tool.ruff]\nline-length = 100\n",
            "svc/requirements.txt": "langgraph\n",
            "svc/app/graph.py": GRAPH,
        },
    )

    result = _walk(tmp_path)

    agent = _agent(result, "svc/app/graph.py")
    assert agent.subfolder == "svc"
    assert ("project requirements.txt", "svc/requirements.txt", 0) in agent.evidence


@pytest.mark.parametrize(
    "root_pyproject",
    [
        '[project]\nname = "demo"\n',
        '[build-system]\nrequires = ["setuptools"]\nbuild-backend = "setuptools.build_meta"\n',
        '[tool.poetry]\nname = "demo"\n',
        '[tool.setuptools]\npackages = ["app"]\n',
        "[not valid toml = =\n",
    ],
    ids=["pep621", "build_system", "poetry", "setuptools", "invalid_toml"],
)
def test_real_pyproject_manifests_still_anchor_the_project_folder(
    tmp_path: Path, root_pyproject: str
) -> None:
    _write(tmp_path, {"pyproject.toml": root_pyproject, "src/app/graph.py": GRAPH})

    result = _walk(tmp_path)

    agent = _agent(result, "src/app/graph.py")
    assert agent.subfolder == ""
    assert ("project pyproject.toml", "pyproject.toml", 0) in agent.evidence


def test_describe_entry_ignores_tool_only_root_pyproject(tmp_path: Path) -> None:
    _write(
        tmp_path,
        {
            "pyproject.toml": "[tool.pyright]\nuseLibraryCodeForTypes = false\n",
            "agents/agent.py": (
                "import os\nfrom anthropic import Anthropic\n"
                "Anthropic()\nos.getenv('AGENTS_KEY')\n"
            ),
            "managed/other.py": "import os\nos.environ['UNRELATED_SECRET']\n",
        },
    )

    candidate = describe_entry(tmp_path, "agents/agent.py", "wrong", deadline=FOREVER)

    assert candidate is not None
    assert candidate.subfolder == "agents"
    assert candidate.env_names == ("AGENTS_KEY", "ANTHROPIC_API_KEY")


def test_pyproject_inspection_respects_per_file_and_total_byte_caps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool_only = "[tool.pyright]\nuseLibraryCodeForTypes = false\n"
    _write(
        tmp_path,
        {
            "a/pyproject.toml": tool_only,
            "b/pyproject.toml": tool_only,
            "big/pyproject.toml": tool_only + ("# " + "x" * 100 + "\n"),
        },
    )
    monkeypatch.setattr(scan_walk, "_PYPROJECT_BYTES", len(tool_only) + 10)
    monkeypatch.setattr(scan_walk, "_PYPROJECTS_BYTES", len(tool_only))
    projects = scan_walk._Projects(os.fspath(tmp_path), scan_walk._PROJECT_FILES)

    # First small file is inspected and rejected as tool-only.
    assert projects.file_in("a") is None
    # Total byte budget is now reached, so subsequent pyproject.toml files fail open.
    assert projects.file_in("b") == "pyproject.toml"
    # Per-file cap also fails open when checked with a fresh budget.
    fresh = scan_walk._Projects(os.fspath(tmp_path), scan_walk._PROJECT_FILES)
    assert fresh.file_in("big") == "pyproject.toml"


def test_multi_agent_parent_absorbs_children_across_coordinator_shapes(
    tmp_path: Path,
) -> None:
    # 1. langgraph.json declared supervisor absorbs framework workers it imports.
    lg = tmp_path / "lg"
    _write(
        lg,
        {
            "langgraph.json": json.dumps(
                {"graphs": {"supervisor": "./src/supervisor.py:graph"}}
            ),
            "src/supervisor.py": (
                "from src.workers.researcher import research_agent\n"
                "from src.workers.coder import coder_agent\n"
                "graph = research_agent\n"
            ),
            "src/workers/researcher.py": GRAPH,
            "src/workers/coder.py": GRAPH,
        },
    )
    lg_result = _walk(lg)
    assert _entries(lg_result) == ["src/supervisor.py"]
    assert lg_result.agents[0].builds == ("langgraph",)

    # 2. Thin client orchestrator in the same project absorbs framework sub-agents.
    thin = tmp_path / "thin"
    _write(
        thin,
        {
            "requirements.txt": "langgraph\nopenai\n",
            "orchestrator.py": (
                CLIENT
                + "from sub_agents.billing import billing\n"
                + "from sub_agents.shipping import shipping\n"
            ),
            "sub_agents/__init__.py": "",
            "sub_agents/billing.py": GRAPH,
            "sub_agents/shipping.py": GRAPH,
        },
    )
    thin_result = _walk(thin)
    assert _entries(thin_result) == ["orchestrator.py"]
    assert thin_result.agents[0].subfolder == ""
    assert thin_result.agents[0].builds == ("langgraph",)

    # 3. Plain Python coordinator entrypoint in the same project unites 2+ sub-agents.
    plain = tmp_path / "plain"
    _write(
        plain,
        {
            "requirements.txt": "langgraph\n",
            "main.py": (
                "from agents.triage import triage\n"
                "from agents.refund import refund\n"
                "supervisor = create_supervisor([triage, refund])\n"
            ),
            "agents/triage.py": GRAPH,
            "agents/refund.py": GRAPH,
        },
    )
    plain_result = _walk(plain)
    assert _entries(plain_result) == ["main.py"]
    assert plain_result.agents[0].subfolder == ""
    assert plain_result.agents[0].builds == ("langgraph",)
    assert not any(
        kind == "agent_py" for kind, _, _ in plain_result.agents[0].evidence
    )

    # 4. langgraph.json async subagents referenced by graph_id (no Python import).
    deep = tmp_path / "deep"
    _write(
        deep,
        {
            "langgraph.json": json.dumps(
                {
                    "graphs": {
                        "agent": "./graphs/python/src/agent.py:graph",
                        "researcher": "./graphs/python/src/researcher.py:graph",
                        "coder": "./graphs/python/src/coder.py:graph",
                    }
                }
            ),
            "graphs/python/pyproject.toml": "",
            "graphs/python/src/agent.py": (
                "from deepagents import create_deep_agent\n"
                'SUBAGENTS = [{"name": "researcher", "graph_id": "researcher"},'
                ' {"name": "coder", "graph_id": "coder"}]\n'
                "graph = create_deep_agent(subagents=SUBAGENTS)\n"
            ),
            "graphs/python/src/researcher.py": GRAPH,
            "graphs/python/src/coder.py": GRAPH,
        },
    )
    deep_result = _walk(deep)
    assert _entries(deep_result) == ["graphs/python/src/agent.py"]
    assert deep_result.agents[0].subfolder == "graphs/python"


def test_plain_main_that_picks_one_of_two_agents_keeps_both(tmp_path: Path) -> None:
    _write(
        tmp_path,
        {
            "requirements.txt": "langgraph\n",
            "main.py": (
                "import sys\n"
                "from agents.support import support\n"
                "from agents.sales import sales\n"
                "app = {'support': support, 'sales': sales}[sys.argv[1]]\n"
            ),
            "agents/support.py": GRAPH,
            "agents/sales.py": GRAPH,
        },
    )
    assert _entries(_walk(tmp_path)) == ["agents/sales.py", "agents/support.py"]


def test_graph_id_resolves_inside_its_own_langgraph_project(tmp_path: Path) -> None:
    _write(
        tmp_path,
        {
            "a_proj/langgraph.json": json.dumps({"graphs": {"agent": "./a.py:graph"}}),
            "a_proj/a.py": GRAPH,
            "b_proj/langgraph.json": json.dumps(
                {"graphs": {"supervisor": "./sup.py:graph", "agent": "./sub.py:graph"}}
            ),
            "b_proj/sup.py": (
                "from deepagents import create_deep_agent\n"
                'SUBS = [{"name": "x", "graph_id": "agent"}]\n'
                "graph = create_deep_agent(subagents=SUBS)\n"
            ),
            "b_proj/sub.py": GRAPH,
        },
    )
    assert _entries(_walk(tmp_path)) == ["a_proj/a.py", "b_proj/sup.py"]


def test_graph_id_named_outside_a_sub_agent_spec_absorbs_nothing(tmp_path: Path) -> None:
    _write(
        tmp_path,
        {
            "langgraph.json": json.dumps(
                {"graphs": {"alpha": "./alpha.py:graph", "beta": "./beta.py:graph"}}
            ),
            "alpha.py": GRAPH,
            "beta.py": GRAPH + 'settings = dict(assistant="x", graph_id="alpha")\n',
        },
    )
    assert _entries(_walk(tmp_path)) == ["alpha.py", "beta.py"]


def test_a_docstring_about_orchestration_is_not_a_delegation_sign(tmp_path: Path) -> None:
    _write(
        tmp_path,
        {
            "requirements.txt": "langgraph\n",
            "main.py": (
                '"""Orchestrates nothing: picks one agent from the command line."""\n'
                "import sys\n"
                "from agents.support import support\n"
                "from agents.sales import sales\n"
                "app = {'support': support, 'sales': sales}[sys.argv[1]]\n"
            ),
            "agents/support.py": GRAPH,
            "agents/sales.py": GRAPH,
        },
    )
    assert _entries(_walk(tmp_path)) == ["agents/sales.py", "agents/support.py"]


DELEGATING_SOURCES = {
    "langgraph_supervisor": (
        "from langgraph_supervisor import create_supervisor\n"
        "workflow = create_supervisor(\n"
        "    [research, math],\n"
        "    model=model,\n"
        ")\n"
    ),
    "langgraph_swarm": (
        "from langgraph_swarm import create_handoff_tool, create_swarm\n"
        "app = create_swarm([alice, bob], default_active_agent='Alice').compile()\n"
    ),
    "openai_agents_handoffs": (
        "from agents import Agent\n"
        "triage = Agent(name='Triage', handoffs=[spanish, english])\n"
    ),
    "openai_agents_handoff_call": (
        "from agents import Agent, handoff\n"
        "triage = Agent(name='t', tools=[lookup], **{'x': handoff(refund)})\n"
    ),
    "deepagents_async_subagents": (
        "from deepagents import AsyncSubAgent, create_deep_agent\n"
        "SUBAGENTS: list[AsyncSubAgent] = [{'name': 'coder', 'graph_id': 'coder'}]\n"
        "graph = create_deep_agent(model=model, async_subagents=SUBAGENTS)\n"
    ),
    "adk_sub_agents": (
        "from google.adk.agents import LlmAgent\n"
        "root_agent = LlmAgent(name='coordinator', sub_agents=[greeter, executor])\n"
    ),
    "crewai_crew": (
        "from crewai import Crew\n"
        "crew = Crew(agents=[researcher, writer], tasks=[research, write])\n"
    ),
    "transfer_call": (
        "def route(message):\n"
        "    return transfer_to_refunds(message)\n"
    ),
    "transfer_listed": (
        "def transfer_to_sales():\n"
        "    return sales\n"
        "triage = Agent(name='triage', functions=[transfer_to_sales])\n"
    ),
    "agno_team_members": (
        "from agno.team import Team\n"
        "team = Team(name='support', members=[researcher, writer], model=model)\n"
    ),
    "llamaindex_agent_workflow": (
        "from llama_index.core.agent.workflow import AgentWorkflow\n"
        "workflow = AgentWorkflow(agents=[research, write], root_agent=research.name)\n"
    ),
    "parameter_default_call": "def build(app=create_supervisor([research, math])):\n    return app\n",
    "annotated_parameter_default_call": (
        "def build(handoffs: list[str] = None, app: 'object' = create_swarm([a, b])) -> None:\n"
        "    return app\n"
    ),
    "lambda_default_argument": (
        "pick = lambda agent=Agent(name='t', handoffs=[a, b]): agent\n"
    ),
    "fstring_call": 'print(f"built {create_supervisor([research, math])!r:>10}")\n',
    "fstring_argument": "print(f\"{Team(name='t', members=[a, b])}\")\n",
    "nested_fstring_call": "print(f\"{f'{create_swarm([a, b])}'}\")\n",
}

NON_DELEGATING_SOURCES = {
    "docstring": '"""The supervisor hands off to sub_agents and orchestrates delegation."""\n',
    "comment": "# supervisor: handoff to sub_agents, the orchestrator delegates\nx = 1\n",
    "log_string": (
        "import logging\n"
        "logging.getLogger(__name__).info('handoff')\n"
        "print('supervisor')\n"
    ),
    "supervisor_note": "supervisor_note = 'x'\nhandoff_count = 0\nsub_agents_seen = []\n",
    "dict_keys": "settings = {'handoffs': [], 'sub_agents': [], 'supervisor': 'x'}\n",
    "parameters": (
        "def build(handoffs=None, *, sub_agents=()):\n"
        "    return handoffs\n"
        "pick = lambda subagents=None: subagents\n"
    ),
    "transfer_defined_only": "def transfer_to_sales():\n    return 1\n",
    "named_functions": "def orchestrate(a):\n    return delegate(a)\nsupervisor(orchestrate(1))\n",
    "team_without_members": "from agno.team import Team\nteam = Team(name='x', mode='coordinate')\n",
    "members_on_other_calls": (
        "group = Group(members=[alice, bob])\n"
        "team = Team(name='x', roster=Roster(members=[alice, bob]))\n"
    ),
    "agents_on_other_calls": (
        "registry = Registry(agents=[a, b])\n"
        "workflow = AgentWorkflow.from_tools_or_functions([search], agents=None, llm=llm)\n"
    ),
    "team_and_workflow_words": (
        '"""Builds a Team(members=[a, b]) or an AgentWorkflow(agents=[a, b]) later."""\n'
        "# team = Team(members=[a, b])\n"
        "members = [a, b]\n"
        "agents = {'members': members, 'agents': members}\n"
    ),
    "annotated_parameters": (
        "def build(handoffs: list[str] = None, sub_agents: 'list' = (), *, subagents=DEFAULT) -> list:\n"
        "    return [handoffs]\n"
        "def plan(pick=lambda handoffs=None: handoffs, sub_agents=None):\n"
        "    return pick\n"
    ),
    "fstring_text": (
        'print(f"create_supervisor( {name} handoffs=[x] transfer_to_{dest}(")\n'
        "note = f\"{'create_swarm(' + name} Team(members={count}) AgentWorkflow(agents=)\"\n"
    ),
}


@pytest.mark.parametrize("name", sorted(DELEGATING_SOURCES))
def test_a_delegation_call_or_argument_is_a_delegation_sign(name: str) -> None:
    facts = scan_walk._python_facts(DELEGATING_SOURCES[name].encode(), frozenset())
    assert facts.delegates


@pytest.mark.parametrize("name", sorted(NON_DELEGATING_SOURCES))
def test_delegation_words_outside_a_call_are_not_a_delegation_sign(name: str) -> None:
    facts = scan_walk._python_facts(NON_DELEGATING_SOURCES[name].encode(), frozenset())
    assert not facts.delegates


@pytest.mark.parametrize(
    ("main", "expected"),
    [
        (
            "from agents.support import support\n"
            "from agents.sales import sales\n"
            "app = create_supervisor([support, sales])\n",
            ["main.py"],
        ),
        (
            "import logging\n"
            "from agents.support import support\n"
            "from agents.sales import sales\n"
            "supervisor_note = 'handoff'\n"
            "logging.info('supervisor')\n"
            "app = {'support': support, 'sales': sales}[supervisor_note]\n",
            ["agents/sales.py", "agents/support.py"],
        ),
    ],
    ids=["call", "words"],
)
def test_a_generic_main_is_a_parent_only_when_it_calls_into_delegation(
    tmp_path: Path, main: str, expected: list[str]
) -> None:
    _write(
        tmp_path,
        {
            "requirements.txt": "langgraph\n",
            "main.py": main,
            "agents/support.py": GRAPH,
            "agents/sales.py": GRAPH,
        },
    )
    assert _entries(_walk(tmp_path)) == expected


TEAM_CHILDREN = {
    "agno": (
        "agno\n",
        "from agno.agent import Agent\n{name} = Agent(name='{name}', model=model)\n",
    ),
    "llama_index": (
        "llama-index\n",
        "from llama_index.core.agent.workflow import FunctionAgent\n"
        "{name} = FunctionAgent(name='{name}', llm=llm, tools=[])\n",
    ),
}


@pytest.mark.parametrize(
    ("framework", "constructor", "call", "expected"),
    [
        (
            "agno",
            "from agno.team import Team\n",
            "team = Team(name='desk', members=[support, sales])\n",
            ["main.py"],
        ),
        (
            "agno",
            "from agno.team import Team\n",
            "team = Team(name='desk')\nteam.add(Group(members=[support, sales]))\n",
            ["agents/sales.py", "agents/support.py"],
        ),
        (
            "llama_index",
            "from llama_index.core.agent.workflow import AgentWorkflow\n",
            "app = AgentWorkflow(agents=[support, sales], root_agent=support.name)\n",
            ["main.py"],
        ),
        (
            "llama_index",
            "from llama_index.core.agent.workflow import AgentWorkflow\n",
            "app = AgentWorkflow.from_tools_or_functions([support, sales], llm=llm)\n",
            ["agents/sales.py", "agents/support.py"],
        ),
    ],
    ids=[
        "agno_members",
        "agno_no_members",
        "llamaindex_agents",
        "llamaindex_from_tools",
    ],
)
def test_a_generic_main_on_a_team_or_agent_workflow_is_a_parent_only_when_it_passes_agents(
    tmp_path: Path, framework: str, constructor: str, call: str, expected: list[str]
) -> None:
    requirements, child = TEAM_CHILDREN[framework]
    _write(
        tmp_path,
        {
            "requirements.txt": requirements,
            "agents/common.py": constructor,
            "agents/support.py": child.format(name="support"),
            "agents/sales.py": child.format(name="sales"),
            "main.py": (
                "from agents.common import Team, AgentWorkflow\n"
                "from agents.support import support\n"
                "from agents.sales import sales\n" + call
            ),
        },
    )
    assert _entries(_walk(tmp_path)) == expected


@pytest.mark.parametrize("argument", ["async_subagents", "subagents"], ids=["upstream", "patched"])
def test_the_async_deep_agents_reference_scans_as_one_parent(
    tmp_path: Path, argument: str
) -> None:
    worker = (
        '"""Coder subagent graph, launched by the supervisor as an async subagent."""\n'
        "from langchain.agents import create_agent\n"
        "graph = create_agent(model=model, tools=[], system_prompt='x')\n"
    )
    _write(
        tmp_path,
        {
            "langgraph.json": json.dumps(
                {
                    "dependencies": ["./graphs/python"],
                    "graphs": {
                        "agent": "./graphs/python/src/agent.py:graph",
                        "researcher": "./graphs/python/src/researcher.py:graph",
                        "coder": "./graphs/python/src/coder.py:graph",
                    },
                }
            ),
            "graphs/python/pyproject.toml": "[project]\nname = 'async-subagents'\n",
            "graphs/python/src/__init__.py": "",
            "graphs/python/src/agent.py": (
                "from deepagents import AsyncSubAgent, create_deep_agent\n"
                "ASYNC_SUBAGENTS: list[AsyncSubAgent] = [\n"
                '    {"name": "researcher", "graph_id": "researcher"},\n'
                '    {"name": "coder", "graph_id": "coder"},\n'
                "]\n"
                f"graph = create_deep_agent(model=model, {argument}=ASYNC_SUBAGENTS)\n"
            ),
            "graphs/python/src/researcher.py": worker,
            "graphs/python/src/coder.py": worker,
        },
    )
    result = _walk(tmp_path)
    assert _entries(result) == ["graphs/python/src/agent.py"]
    assert result.agents[0].subfolder == "graphs/python"


def _kinds(candidate: Candidate) -> dict[str, str]:
    return {name: kind for name, kind, _, _ in candidate.env_reads}


def test_reads_through_a_copy_or_a_parameter_bound_to_the_environment_are_listed(
    tmp_path: Path,
) -> None:
    _write(
        tmp_path,
        {
            "agent.py": GRAPH
            + "import os\n"
            "def create_model(env=None):\n"
            "    env = dict(os.environ if env is None else env)\n"
            "    return env.get('LIVE_MODEL'), env.get('AGENT_FAKE_MODEL', '')\n",
            "settings.py": "import os\n"
            "from typing import Any\n"
            "def live_settings(env: Any = os.environ):\n"
            "    return (env.get('AGENTCC_MODEL') or '').strip(), env['GATEWAY_URL']\n"
            "COPY = os.environ.copy()\n"
            "COPY.get('COPIED_FLAG', '0')\n",
            "other.py": "def build(env):\n    return env.get('NOT_THE_ENVIRONMENT')\n",
        },
    )

    [agent] = _walk(tmp_path).agents

    assert set(agent.env_names) == {
        "AGENTCC_MODEL",
        "AGENT_FAKE_MODEL",
        "COPIED_FLAG",
        "GATEWAY_URL",
        "LIVE_MODEL",
    }
    assert _kinds(agent) == {
        "AGENTCC_MODEL": "optional",
        "AGENT_FAKE_MODEL": "unclear",
        "COPIED_FLAG": "optional",
        "GATEWAY_URL": "required",
        "LIVE_MODEL": "unclear",
    }


@pytest.mark.parametrize(
    ("code", "kind"),
    [
        ("x = os.environ['KEY']\n", "required"),
        ("x = os.getenv('KEY', 'fallback')\n", "optional"),
        ("x = os.getenv('KEY', '')\n", "unclear"),
        ("x = os.environ.get('KEY', None)\n", "unclear"),
        ("x = os.getenv('KEY', default='')\n", "unclear"),
        ("client = Client(api_key=os.environ.get('KEY', ''))\n", "required"),
        ("settings = Settings(key=os.environ.get('KEY', ''))\n", "unclear"),
        ("x = os.environ.get('KEY') or 'fallback'\n", "optional"),
        ("x = os.environ.get('KEY') == '1'\n", "optional"),
        ("x = os.getenv('KEY')\n", "unclear"),
        ("x = os.getenv('KEY')\nif not x:\n    raise SystemExit('set KEY')\n", "required"),
        ("x = os.getenv('KEY')\nassert x\n", "required"),
        ("if os.getenv('KEY') is None:\n    sys.exit(1)\n", "required"),
        ("client = Client(api_key=os.environ.get('KEY'))\n", "required"),
        ("client = Client(token=os.getenv('KEY'))\n", "required"),
        ("client = Client(model=os.getenv('KEY'))\n", "unclear"),
        ("if mode:\n    x = os.environ['KEY']\n", "unclear"),
        ("try:\n    x = os.environ['KEY']\nexcept KeyError:\n    x = None\n", "optional"),
        (
            "def f(fake):\n    if fake:\n        return None\n"
            "    return Client(api_key=os.getenv('KEY'))\n",
            "unclear",
        ),
        ("os.environ['KEY'] = 'set-by-the-code'\n", "optional"),
    ],
)
def test_each_read_kind_is_decided_from_the_code(
    tmp_path: Path, code: str, kind: str
) -> None:
    _write(tmp_path, {"agent.py": GRAPH + "import os, sys\n" + code})

    [agent] = _walk(tmp_path).agents

    assert _kinds(agent) == {"KEY": kind}
    assert agent.required_env == (("KEY",) if kind == "required" else ())
    assert agent.unclear_env == (("KEY",) if kind == "unclear" else ())


@pytest.mark.parametrize(
    ("code", "kind"),
    [
        ("x = os.getenv('{name}', 'fallback')\n", "optional"),
        ("x = os.environ.get('{name}') or ''\n", "optional"),
        ("x = os.getenv('{name}')\n", "unclear"),
        ("if mode:\n    x = os.environ['{name}']\n", "unclear"),
        (
            "def f(fake):\n    if fake:\n        return None\n"
            "    return Client(api_key=os.getenv('{name}'))\n",
            "unclear",
        ),
    ],
)
@pytest.mark.parametrize("name", ["OPENAI_API_KEY", "AGENTCC_API_KEY", "LIVEKIT_URL"])
def test_a_key_the_platform_validates_keeps_the_kind_its_read_gives(
    tmp_path: Path, code: str, kind: str, name: str
) -> None:
    validated = tmp_path / "validated"
    other = tmp_path / "other"
    script = tmp_path / "script"
    _write(validated, {"agent.py": GRAPH + "import os\n" + code.format(name=name)})
    _write(
        other, {"agent.py": GRAPH + "import os\n" + code.format(name="GROQ_API_KEY")}
    )
    _write(
        script,
        {
            "web/agent.ts": f"const a = process.env.{name} ?? '';\n"
            "const b = process.env.GROQ_API_KEY ?? '';\n",
        },
    )

    [kept] = _walk(validated).agents
    [plain] = _walk(other).agents
    described = describe_entry(script, "web/agent.ts", "web", deadline=FOREVER)

    assert _kinds(kept) == {name: kind}
    assert _kinds(plain) == {"GROQ_API_KEY": kind}
    assert kept.required_env == ()
    assert kept.unclear_env == ((name,) if kind == "unclear" else ())
    assert described is not None
    assert _kinds(described) == {name: "optional", "GROQ_API_KEY": "optional"}


def test_validated_keys_read_with_a_fallback_and_a_branch_are_not_required(
    tmp_path: Path,
) -> None:
    _write(
        tmp_path,
        {
            "agent.py": GRAPH
            + "import os\nfrom openai import OpenAI\nfrom anthropic import Anthropic\n"
            "OPENAI = os.getenv('OPENAI_API_KEY', '')\n"
            "ANTHROPIC = os.getenv('ANTHROPIC_API_KEY', '')\n"
            "if OPENAI:\n    client = OpenAI(api_key=OPENAI)\n"
            "else:\n    client = Anthropic(api_key=ANTHROPIC)\n",
        },
    )

    [agent] = _walk(tmp_path).agents

    assert agent.required_env == ()
    assert _kinds(agent) == {
        "ANTHROPIC_API_KEY": "unclear",
        "OPENAI_API_KEY": "unclear",
    }

    from fi.alk.harness import scan_document

    row = scan_document.Row(
        candidate=agent,
        framework={"name": "langgraph", "version": None, "label": None},
        finished=True,
        found_by_ai=False,
    )
    wired = scan_document._wire_row(row, name="agent", shares=False)

    assert wired["required_env_names"] == []
    assert wired["required_env_choices"] == [["ANTHROPIC_API_KEY", "OPENAI_API_KEY"]]


def test_a_read_behind_a_check_of_the_same_name_is_optional(tmp_path: Path) -> None:
    _write(
        tmp_path,
        {
            "agent.py": GRAPH
            + "import os\n"
            "def data_dir():\n"
            "    if os.environ.get('HR_DATA_DIR'):\n"
            "        return os.environ['HR_DATA_DIR']\n"
            "    return 'data'\n"
            "HOST = '0.0.0.0' if os.environ.get('HOST') is None else os.environ['HOST']\n",
        },
    )

    [agent] = _walk(tmp_path).agents

    assert _kinds(agent) == {"HOST": "optional", "HR_DATA_DIR": "optional"}
    assert agent.required_env == ()


def test_keys_an_sdk_reads_for_itself_are_required_unless_vertex_mode_drops_them(
    tmp_path: Path,
) -> None:
    livekit = tmp_path / "livekit"
    _write(
        livekit,
        {
            "agent.py": "import os\n"
            "from livekit.agents import Agent, AgentSession, WorkerOptions, cli\n"
            "from livekit.plugins import anthropic\n"
            "async def entrypoint(ctx):\n"
            "    session = AgentSession(\n"
            "        llm=anthropic.LLM(model=os.environ.get('ANTHROPIC_MODEL', 'm'),\n"
            "                          api_key=os.environ.get('ANTHROPIC_API_KEY')),\n"
            "    )\n"
            "    await session.start(room=ctx.room, agent=Agent(instructions='hi'))\n"
            "cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint))\n",
        },
    )
    vertex = tmp_path / "vertex"
    _write(
        vertex,
        {
            "bot.py": "import os\nfrom google import genai\n"
            "os.getenv('GOOGLE_GENAI_USE_VERTEXAI', 'true')\ngenai.Client()\n",
        },
    )

    [voice] = _walk(livekit).agents
    [google] = _walk(vertex).agents

    assert set(voice.required_env) == {
        "ANTHROPIC_API_KEY",
        "LIVEKIT_API_KEY",
        "LIVEKIT_API_SECRET",
        "LIVEKIT_URL",
    }
    assert _kinds(voice)["ANTHROPIC_MODEL"] == "optional"
    assert google.required_env == ()


def test_script_reads_with_a_fallback_are_optional_and_asserted_ones_required(
    tmp_path: Path,
) -> None:
    _write(
        tmp_path,
        {
            "web/agent.ts": "const a = process.env.GATEWAY_KEY!;\n"
            "const b = process.env.PORT ?? '8080';\n"
            "const c = process.env.MODEL_NAME;\n",
        },
    )

    described = describe_entry(tmp_path, "web/agent.ts", "web", deadline=FOREVER)

    assert described is not None
    assert {name: (kind, line) for name, kind, _, line in described.env_reads} == {
        "GATEWAY_KEY": ("required", 1),
        "MODEL_NAME": ("unclear", 3),
        "PORT": ("optional", 2),
    }


def test_genai_client_requires_the_gemini_key_and_leaves_the_google_one_optional(
    tmp_path: Path,
) -> None:
    implied = tmp_path / "implied"
    read = tmp_path / "read"
    client = "from google import genai\ngenai.Client()\n"
    _write(implied, {"agent.py": GRAPH + client})
    _write(
        read, {"agent.py": GRAPH + client + "import os\nos.environ['GOOGLE_API_KEY']\n"}
    )

    [only_implied] = _walk(implied).agents
    [also_read] = _walk(read).agents
    described = describe_entry(implied, "agent.py", "", deadline=FOREVER)

    assert _kinds(only_implied) == {
        "GEMINI_API_KEY": "required",
        "GOOGLE_API_KEY": "optional",
    }
    assert described is not None
    assert _kinds(described) == {
        "GEMINI_API_KEY": "required",
        "GOOGLE_API_KEY": "optional",
    }
    assert _kinds(also_read)["GOOGLE_API_KEY"] == "required"


@pytest.mark.parametrize("in_entry", [True, False])
def test_a_local_agents_package_adds_no_openai_key(
    tmp_path: Path, in_entry: bool
) -> None:
    local = "from agents import Agent\nhelper = Agent()\n"
    graph = (
        "from langgraph.graph import StateGraph\n"
        "from langchain_anthropic import ChatAnthropic\n"
        "llm = ChatAnthropic(model='m')\n"
        "graph = StateGraph(dict)\n"
    )
    files = {"agents/__init__.py": "class Agent:\n    pass\n"}
    if in_entry:
        files["graph.py"] = local + graph
    else:
        files.update({"graph.py": graph, "helper.py": local})
    _write(tmp_path, files)

    agent = _agent(_walk(tmp_path), "graph.py")
    described = describe_entry(tmp_path, "graph.py", "", deadline=FOREVER)

    assert "ANTHROPIC_API_KEY" in agent.required_env
    assert "OPENAI_API_KEY" not in agent.env_names
    assert described is not None and "OPENAI_API_KEY" not in described.env_names


def test_the_agents_sdk_default_key_is_optional_when_models_carry_their_own_client(
    tmp_path: Path,
) -> None:
    _write(
        tmp_path,
        {
            "app/engine.py": "import os\n"
            "from agents import Agent, OpenAIChatCompletionsModel, Runner\n"
            "from openai import AsyncOpenAI\n"
            "model = OpenAIChatCompletionsModel(\n"
            "    model='m',\n"
            "    openai_client=AsyncOpenAI(api_key=os.environ['GATEWAY_API_KEY']),\n"
            ")\n"
            "triage = Agent(name='triage', model=model)\n"
            "Runner.run_sync(triage, 'hi')\n",
            "app/chat.py": "from agents import Agent\n"
            "from app.engine import model, triage\n"
            "helper = Agent(name='helper', model=model)\n"
            "tool = helper.as_tool(tool_name='helper', tool_description='d')\n",
        },
    )

    agent = _agent(_walk(tmp_path), "app/chat.py")
    described = describe_entry(tmp_path, "app/chat.py", "", deadline=FOREVER)

    for row in (agent, described):
        assert row is not None
        assert "OPENAI_API_KEY" in row.env_names
        assert "OPENAI_API_KEY" not in row.required_env
        assert "OPENAI_API_KEY" not in row.unclear_env
        assert "GATEWAY_API_KEY" in row.required_env


def test_a_local_agents_package_keeps_the_frameworks_an_entry_absorbs(
    tmp_path: Path,
) -> None:
    _write(
        tmp_path,
        {
            "agents/__init__.py": "class Agent:\n    pass\n",
            "agent.py": "from agents import Agent\n"
            "from openai import OpenAI\n"
            "from sub_agents.worker import graph\n"
            "local = Agent()\n"
            "OpenAI()\n",
            "sub_agents/worker.py": GRAPH,
        },
    )

    agent = _agent(_walk(tmp_path), "agent.py")

    assert "openai_agents" not in agent.builds
    assert "langgraph" in agent.builds


def test_required_and_implied_names_survive_fifty_optional_ones(tmp_path: Path) -> None:
    optional = "".join(
        f'OPT_{n:02d} = os.getenv("APP_OPT_{n:02d}", "default")\n'
        for n in range(scan_walk.ENV_NAMES_KEPT)
    )
    _write(
        tmp_path,
        {
            "config.py": "import os\n" + optional,
            "agent.py": "import os\n"
            + CLIENT
            + GRAPH
            + "STRIPE = os.environ['STRIPE_API_KEY']\n"
            "DB = os.getenv('SUPPORT_DB_URL')\n",
        },
    )

    [agent] = _walk(tmp_path).agents
    described = describe_entry(tmp_path, "agent.py", "", deadline=FOREVER)

    for row in (agent, described):
        assert row is not None
        assert len(row.env_names) == scan_walk.ENV_NAMES_KEPT
        assert {"OPENAI_API_KEY", "STRIPE_API_KEY"} <= set(row.required_env)
        assert "SUPPORT_DB_URL" in row.unclear_env


def test_implied_keys_win_the_last_places_over_a_templates_names(
    tmp_path: Path,
) -> None:
    optional = "".join(
        f'OPT_{n:02d} = os.getenv("APP_OPT_{n:02d}", "x")\n'
        for n in range(scan_walk.ENV_NAMES_KEPT - 2)
    )
    _write(
        tmp_path,
        {
            ".env.example": "ANTHROPIC_BASE_URL=\nAWS_ACCESS_KEY_ID=\nAWS_REGION=\n",
            "config.py": "import os\n" + optional,
            "agent.py": "from livekit.agents import Agent, AgentSession\n"
            "session = AgentSession()\n",
        },
    )

    [agent] = _walk(tmp_path).agents

    for key in ("LIVEKIT_URL", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET"):
        assert key in agent.env_names
        assert key in agent.required_env


@pytest.mark.parametrize(
    ("code", "kinds"),
    [
        (
            "assert os.getenv('FIRST_KEY') and os.getenv('SECOND_KEY')\n",
            {"FIRST_KEY": "required", "SECOND_KEY": "required"},
        ),
        ("assert not os.getenv('DISABLE_AUTH')\n", {"DISABLE_AUTH": "unclear"}),
        ("x = os.getenv('DEBUG_FLAG')\nassert x is None\n", {"DEBUG_FLAG": "unclear"}),
        (
            "x = os.getenv('APP_MODE')\nassert x in (None, 'dev')\n",
            {"APP_MODE": "unclear"},
        ),
        ("x = os.getenv('KEY')\nassert x is not None\n", {"KEY": "required"}),
        ("assert os.getenv('KEY') != ''\n", {"KEY": "required"}),
        ("x = os.getenv('KEY') and build()\n", {"KEY": "unclear"}),
    ],
    ids=["and", "not", "is_none", "in_none", "is_not_none", "not_empty", "and_value"],
)
def test_only_or_is_a_fallback_and_only_a_presence_assert_requires(
    tmp_path: Path, code: str, kinds: dict[str, str]
) -> None:
    _write(tmp_path, {"agent.py": GRAPH + "import os\n" + code})

    [agent] = _walk(tmp_path).agents

    assert _kinds(agent) == kinds


def _env_reads_work(reads: int) -> int:
    data = (
        "import os\n"
        "def build(fake):\n"
        "    if fake:\n"
        "        return None\n" + "    x = os.environ['KEY']\n" * reads
    ).encode()
    work = fd._Work(ALLOWANCE)
    found = scan_walk._python_env_reads(data, ("KEY",), work)
    assert found == {"KEY": ("unclear", 5)}
    return work._spent


def test_python_env_reads_charge_the_file_budget_and_grow_linearly() -> None:
    assert 0 < _env_reads_work(1_000)
    assert _env_reads_work(2_000) < 3 * _env_reads_work(1_000)
    with pytest.raises(fd._OverBudget):
        scan_walk._python_env_reads(
            ("import os\n" + "os.environ['KEY']\n" * 50).encode(),
            ("KEY",),
            fd._Work(10),
        )


def test_script_reads_keep_checks_and_destructured_names(tmp_path: Path) -> None:
    _write(
        tmp_path,
        {
            "web/agent.ts": "const db = process.env.SUPPORT_DB_URL?.trim();\n"
            "if (!process.env.AUTH_SECRET || !process.env.WEBHOOK_TOKEN) {\n"
            "  throw new Error('missing');\n"
            "}\n"
            "if (!process.env.FEATURE_FLAG || other) return;\n"
            "const {\n  STRIPE_SECRET_KEY,\n  REGION = 'us',\n  LABEL: label,\n  ...rest\n}"
            " = process.env;\n"
            "const port = process.env.PORT ?? '8080';\n",
        },
    )

    described = describe_entry(tmp_path, "web/agent.ts", "web", deadline=FOREVER)

    assert described is not None
    assert {name: (kind, line) for name, kind, _, line in described.env_reads} == {
        "AUTH_SECRET": ("required", 2),
        "FEATURE_FLAG": ("unclear", 5),
        "LABEL": ("unclear", 9),
        "PORT": ("optional", 12),
        "REGION": ("optional", 8),
        "STRIPE_SECRET_KEY": ("unclear", 7),
        "SUPPORT_DB_URL": ("unclear", 1),
        "WEBHOOK_TOKEN": ("required", 2),
    }


def test_script_reads_follow_a_name_bound_to_process_env(tmp_path: Path) -> None:
    _write(
        tmp_path,
        {
            "web/agent.ts": "export function apply(env = process.env) {\n"
            "  const key = env.AGENTCC_API_KEY?.trim();\n"
            "  const port = env['PORT'] ?? '8080';\n"
            "  return env.hasOwnProperty('X');\n"
            "}\n"
            "export function create({ settings = process.env } = {}) {\n"
            "  if (!settings.GATEWAY_TOKEN) throw new Error('missing');\n"
            "}\n"
            "const other = loadConfig();\n"
            "const label = other.MODEL_NAME;\n",
        },
    )

    described = describe_entry(tmp_path, "web/agent.ts", "web", deadline=FOREVER)

    assert described is not None
    assert {name: (kind, line) for name, kind, _, line in described.env_reads} == {
        "AGENTCC_API_KEY": ("unclear", 2),
        "GATEWAY_TOKEN": ("required", 7),
        "PORT": ("optional", 3),
    }


def test_a_script_without_a_process_env_alias_reads_no_alias(tmp_path: Path) -> None:
    _write(
        tmp_path,
        {
            "web/agent.ts": "const env = loadEnv();\n"
            "const key = env.OPENAI_API_KEY;\n"
            "process.env.REGION = env.REGION;\n",
        },
    )

    described = describe_entry(tmp_path, "web/agent.ts", "web", deadline=FOREVER)

    assert described is not None
    assert {name for name, *_ in described.env_reads} == {"REGION"}


def test_js_projects_monorepo_isolation_and_package_json_evidence(tmp_path: Path) -> None:
    _write(
        tmp_path,
        {
            "apps/alpha/package.json": json.dumps({"name": "alpha", "main": "src/main.ts"}),
            "apps/alpha/.env.example": "ALPHA_KEY=\n",
            "apps/alpha/src/main.ts": (
                "import { StateGraph } from '@langchain/langgraph';\n"
                "const key = process.env.ALPHA_KEY;\n"
                "export const g = new StateGraph<any>(schema);\n"
            ),
            "apps/beta/package.json": json.dumps({"name": "beta", "main": "src/main.ts"}),
            "apps/beta/.env.example": "BETA_KEY=\n",
            "apps/beta/src/main.ts": (
                "import { AgentExecutor } from 'langchain/agents';\n"
                "const key = process.env.BETA_KEY;\n"
                "export const e = new AgentExecutor({ agent, tools: [] });\n"
            ),
        },
    )

    result = _walk(tmp_path)
    by_entry = {agent.entry: agent for agent in result.agents}
    assert sorted(by_entry) == ["apps/alpha/src/main.ts", "apps/beta/src/main.ts"]

    alpha = by_entry["apps/alpha/src/main.ts"]
    beta = by_entry["apps/beta/src/main.ts"]
    assert alpha.subfolder == "apps/alpha"
    assert beta.subfolder == "apps/beta"
    assert alpha.env_names == ("ALPHA_KEY",)
    assert beta.env_names == ("BETA_KEY",)
    assert ("project package.json", "apps/alpha/package.json", 0) in alpha.evidence
    assert ("project package.json", "apps/beta/package.json", 0) in beta.evidence


def test_js_single_top_coordinator_prefers_package_entry_without_colliding_with_index(
    tmp_path: Path,
) -> None:
    # 1. Both src/main.ts and src/index.ts import src/graph.ts -> only src/main.ts wins.
    one = tmp_path / "one"
    _write(
        one,
        {
            "package.json": json.dumps({"main": "dist/main.js"}),
            "src/graph.ts": (
                "import { StateGraph } from '@langchain/langgraph';\n"
                "export const g = new StateGraph<any>(s);\n"
            ),
            "src/main.ts": "import { g } from './graph.js';\nexport const run = () => g;\n",
            "src/index.ts": "export { g } from './graph.js';\n",
        },
    )
    res_one = _walk(one)
    assert [(a.entry, a.subfolder, a.builds) for a in res_one.agents] == [
        ("src/main.ts", "", ("langgraph",))
    ]

    # 2. src/main.ts directly builds StateGraph and barrel src/index.ts re-exports it -> src/main.ts stays.
    two = tmp_path / "two"
    _write(
        two,
        {
            "package.json": json.dumps({"main": "dist/main.js"}),
            "src/main.ts": (
                "import { StateGraph } from '@langchain/langgraph';\n"
                "export const g = new StateGraph<any>(s);\n"
            ),
            "src/index.ts": "export * from './main.js';\n",
        },
    )
    res_two = _walk(two)
    assert [(a.entry, a.subfolder, a.builds) for a in res_two.agents] == [
        ("src/main.ts", "", ("langgraph",))
    ]


def test_js_cross_file_env_layers_and_security_invariants(tmp_path: Path) -> None:
    _write(
        tmp_path,
        {
            "package.json": json.dumps({"main": "dist/main.js"}),
            ".env.example": (
                "AGENTCC_MODEL=gpt-4o-mini\n"
                "AGENTCC_API_KEY=\n"
                "AGENTCC_BASE_URL=\n"
                "VOUCHED_CUSTOM_FLAG=1\n"
                "UNUSED_TEMPLATE_ONLY=never_read\n"
                "HARNESS_OBSERVABILITY_API_KEY=reserved\n"
                "FI_API_KEY=customer_key\n"
                'PEM_BLOB="-----BEGIN '
                'PRIVATE KEY-----\n'
                'MIIEvgIBADANBgkqhkiG9w0BAQEFAASCBKgwggSk=\n'
                '-----END '
                'PRIVATE KEY-----"\n'
            ),
            "src/main.ts": (
                "import { StateGraph } from '@langchain/langgraph';\n"
                "import { loadConfig, loadShorthand, loadDestructured } from './config.js';\n"
                "import { run } from './worker_a.js';\n"
                "const env = process.env;\n"
                "loadConfig(process.env);\n"
                "loadShorthand({ env });\n"
                "loadDestructured(process.env);\n"
                "run(process.env);\n"
                "const pi = Math.PI;\n"
                "const keys = Object.KEYS;\n"
                "export const g = new StateGraph<any>(s);\n"
            ),
            "src/config.ts": (
                "export function loadConfig(src: Record<string, string | undefined>) {\n"
                "  const model = src.AGENTCC_MODEL?.trim() || 'gpt-4o-mini';\n"
                "  if (!src.AGENTCC_API_KEY) throw new Error('missing');\n"
                "  const base = src.AGENTCC_BASE_URL ?? '';\n"
                "  const fiKey = src.FI_API_KEY;\n"
                "  const ignored = src.HARNESS_OBSERVABILITY_API_KEY || src.NODE_OPTIONS || src.HARNESS_WEBHOOK_URL;\n"
                "  return { model, base, fiKey, ignored };\n"
                "}\n"
                "export function loadShorthand({ env }: { env: Record<string, string> }) {\n"
                "  return env.SHORTHAND_TOKEN;\n"
                "}\n"
                "export const loadDestructured = ({ DESTRUCTURED_OPT = '1', DESTRUCTURED_KEY }: any) =>\n"
                "  DESTRUCTURED_OPT + DESTRUCTURED_KEY;\n"
                "export function vouchReader(bag: any) {\n"
                "  return bag.VOUCHED_CUSTOM_FLAG;\n"
                "}\n"
            ),
            "src/worker_a.ts": "export function run(env: any) { return env.WORKER_A_KEY; }\n",
            "src/worker_b.ts": "export function run(env: any) { return env.WORKER_B_KEY; }\n",
        },
    )

    [agent] = _walk(tmp_path).agents
    names = set(agent.env_names)
    assert {
        "AGENTCC_API_KEY",
        "AGENTCC_BASE_URL",
        "AGENTCC_MODEL",
        "DESTRUCTURED_KEY",
        "DESTRUCTURED_OPT",
        "FI_API_KEY",
        "SHORTHAND_TOKEN",
        "VOUCHED_CUSTOM_FLAG",
        "WORKER_A_KEY",
    } <= names
    # Generic-name collision guard: main.ts imports worker_a.ts, not worker_b.ts.
    assert "WORKER_B_KEY" not in names
    # Security & reserved invariants: unused template key, PEM, globals, reserved names never leak.
    for forbidden in (
        "UNUSED_TEMPLATE_ONLY",
        "PEM_BLOB",
        "PI",
        "KEYS",
        "HARNESS_OBSERVABILITY_API_KEY",
        "NODE_OPTIONS",
        "HARNESS_WEBHOOK_URL",
    ):
        assert forbidden not in names
    assert _kinds(agent)["AGENTCC_API_KEY"] == "required"
    assert _kinds(agent)["AGENTCC_MODEL"] == "optional"
    assert _kinds(agent)["DESTRUCTURED_OPT"] == "optional"


def test_js_explicit_tools_win_over_fallback_and_skip_test_files(tmp_path: Path) -> None:
    explicit_repo = tmp_path / "explicit"
    _write(
        explicit_repo,
        {
            "src/graph.ts": (
                "import { StateGraph } from '@langchain/langgraph';\n"
                "import { ToolNode } from '@langchain/langgraph/prebuilt';\n"
                "import { tools } from './tools.js';\n"
                "const node = new ToolNode([a1, a2, a3, a4, a5, a6]);\n"
                "export const g = new StateGraph<any>(s).addNode('tools', node);\n"
            ),
            "src/tools.ts": (
                "import { tool } from '@langchain/core/tools';\n"
                + "".join(
                    f"export const a{i} = tool(async () => 'ok', {{ name: 'tool_{i}' }});\n"
                    for i in range(1, 7)
                )
            ),
            "src/tools.test.ts": (
                "import { tool } from '@langchain/core/tools';\n"
                "const testOnly = tool(async () => 'ok', { name: 'test_only_tool' });\n"
            ),
            "src/__tests__/mock.ts": (
                "import { tool } from '@langchain/core/tools';\n"
                "const mockOnly = tool(async () => 'ok', { name: 'mock_only_tool' });\n"
            ),
        },
    )
    [agent] = _walk(explicit_repo).agents
    assert agent.tools == 6

    fallback_repo = tmp_path / "fallback"
    _write(
        fallback_repo,
        {
            "src/graph.ts": (
                "import { StateGraph } from '@langchain/langgraph';\n"
                "import { ToolNode } from '@langchain/langgraph/prebuilt';\n"
                "const node = new ToolNode([searchTool, scoreTool, emailTool]);\n"
                "export const g = new StateGraph<any>(s).addNode('tools', node);\n"
            ),
        },
    )
    [fallback_agent] = _walk(fallback_repo).agents
    assert fallback_agent.tools == 3


def test_describe_entry_js_skips_tests_dist_minified_and_matches_walk_layers(
    tmp_path: Path,
) -> None:
    _write(
        tmp_path,
        {
            "package.json": json.dumps({"name": "web", "main": "src/agent.ts"}),
            ".env.example": "VOUCHED_KEY=\n",
            "src/agent.ts": (
                "import { load } from './cfg.js';\n"
                "import { ToolNode } from '@langchain/langgraph/prebuilt';\n"
                "load(process.env);\n"
                "export const tn = new ToolNode([t1, t2]);\n"
            ),
            "src/cfg.ts": (
                "export function load(env: Record<string, string>) { return env.PASSED_KEY; }\n"
                "export const extra = (bag: any) => bag.VOUCHED_KEY;\n"
            ),
            "src/agent.test.ts": "const x = process.env.TEST_ONLY_ENV;\n",
            "src/__tests__/helper.ts": "const x = process.env.TESTS_DIR_ENV;\n",
            "dist/bundle.js": "const x = process.env.DIST_ONLY_ENV;\n",
            "src/minified.js": "const x = process.env.MINIFIED_ENV; " + "a" * 70_000 + "\n",
        },
    )

    described = describe_entry(tmp_path, "src/agent.ts", "", deadline=FOREVER)
    assert described is not None
    assert set(described.env_names) == {"PASSED_KEY", "VOUCHED_KEY"}
    assert described.tools == 2


def test_max_js_joined_cap_drops_excess_js_files_without_starving_python_agents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(scan_walk, "_MAX_JS_JOINED", 3)
    files = {
        f"js/m{i:02}.ts": (
            f"import {{ v{(i + 1) % 6} }} from './m{(i + 1) % 6:02}.js';\n"
            f"export const v{i} = process.env.JS_VAR_{i} || v{(i + 1) % 6};\n"
        )
        for i in range(6)
    }
    files["py/agent.py"] = GRAPH
    _write(tmp_path, files)

    result = _walk(tmp_path)
    assert result.stopped == ""
    assert result.js_imports_capped is True
    assert _entries(result) == ["py/agent.py"]


def test_mixed_repo_isolates_env_keys_and_tools_between_python_and_js(
    tmp_path: Path,
) -> None:
    # 1. Python agent beside Next.js frontend: zero frontend env vars, implied keys, or tools leak.
    py_repo = tmp_path / "py_beside_js"
    _write(
        py_repo,
        {
            "pyproject.toml": "[project]\nname = 'py-bot'\n",
            "graph.py": (
                GRAPH
                + "import os\n"
                + "from langchain_core.tools import tool\n"
                + "@tool\n"
                + "def lookup_order(order_id: str) -> str:\n"
                + "    return os.environ['DB_URL']\n"
            ),
            "frontend/src/auth.ts": (
                "import { ChatOpenAI } from '@langchain/openai';\n"
                "import { tool } from '@langchain/core/tools';\n"
                "if (!process.env.NEXTAUTH_SECRET) throw new Error('missing');\n"
                "if (!process.env.STRIPE_SECRET_KEY) throw new Error('missing');\n"
                "export const t1 = tool(async () => 'a', { name: 'fe_one' });\n"
                "export const t2 = tool(async () => 'b', { name: 'fe_two' });\n"
                "export const t3 = tool(async () => 'c', { name: 'fe_three' });\n"
                "export const llm = new ChatOpenAI({ model: 'gpt-4o' });\n"
            ),
        },
    )
    by_entry = {a.entry: a for a in _walk(py_repo).agents}
    assert set(by_entry) == {"graph.py", "frontend/src/auth.ts"}
    py_walk = by_entry["graph.py"]
    fe_walk = by_entry["frontend/src/auth.ts"]
    assert set(fe_walk.env_names) == {
        "NEXTAUTH_SECRET",
        "STRIPE_SECRET_KEY",
        "OPENAI_API_KEY",
    }
    assert "DB_URL" not in fe_walk.env_names
    assert fe_walk.tools == 3
    [py_upload] = _walk(py_repo, upload=True).agents
    py_desc = describe_entry(py_repo, "graph.py", "", deadline=FOREVER)
    assert py_desc is not None
    for cand in (py_walk, py_upload, py_desc):
        assert cand.env_names == ("DB_URL",)
        assert cand.required_env == ("DB_URL",)
        assert cand.tools == 1

    # 2. 60 required frontend env vars must never evict the Python agent's DB_URL past 50-name cap.
    evict_repo = tmp_path / "evict_guard"
    fe_lines = "".join(
        f"if (!process.env.FE_VAR_{i:02d}) throw new Error('missing');\n"
        for i in range(60)
    )
    _write(
        evict_repo,
        {
            "graph.py": GRAPH + "import os\nos.environ['DB_URL']\n",
            "frontend/src/env.ts": fe_lines,
        },
    )
    [evict_agent] = _walk(evict_repo, upload=True).agents
    assert evict_agent.env_names == ("DB_URL",)
    assert evict_agent.required_env == ("DB_URL",)

    # 3. Reverse direction: JS agent beside Python helpers keeps only JS env vars, keys, and tools.
    js_repo = tmp_path / "js_beside_py"
    _write(
        js_repo,
        {
            "package.json": json.dumps({"main": "src/main.ts"}),
            "src/main.ts": (
                "import { StateGraph } from '@langchain/langgraph';\n"
                "import { tool } from '@langchain/core/tools';\n"
                "if (!process.env.AGENTCC_API_KEY) throw new Error('missing');\n"
                "export const a = tool(async () => 'a', { name: 'js_a' });\n"
                "export const b = tool(async () => 'b', { name: 'js_b' });\n"
                "export const g = new StateGraph<any>(s);\n"
            ),
            "backend/helper.py": (
                "import os\n"
                "from openai import OpenAI\n"
                "from langchain_core.tools import tool\n"
                "OpenAI()\n"
                "secret = os.environ['PY_ONLY_SECRET']\n"
                "@tool\ndef p1(): pass\n"
                "@tool\ndef p2(): pass\n"
                "@tool\ndef p3(): pass\n"
            ),
        },
    )
    js_walk = next(a for a in _walk(js_repo).agents if a.entry == "src/main.ts")
    [js_upload] = _walk(js_repo, upload=True).agents
    js_desc = describe_entry(js_repo, "src/main.ts", "", deadline=FOREVER)
    assert js_desc is not None
    for cand in (js_walk, js_upload, js_desc):
        assert cand.env_names == ("AGENTCC_API_KEY",)
        assert cand.required_env == ("AGENTCC_API_KEY",)
        assert cand.tools == 2

    # 4. Cross-language sharing must not shrink Python src/agent.py's GitHub subfolder from "" to "src".
    shared_root = tmp_path / "shared_root"
    _write(
        shared_root,
        {
            "pyproject.toml": "[project]\nname = 'svc'\n",
            "package.json": json.dumps({"name": "web"}),
            "src/agent.py": GRAPH + "import os\nos.environ['ROOT_PY_KEY']\n",
            "web/suggest.ts": (
                "import { ChatOpenAI } from '@langchain/openai';\n"
                "export const llm = new ChatOpenAI({}).bindTools([t]);\n"
            ),
        },
    )
    py_shared = next(a for a in _walk(shared_root).agents if a.entry == "src/agent.py")
    assert py_shared.subfolder == ""

    # 5. Side-folder JS agent on upload still resolves Layer 2 env and fallback tools via local js_paths.
    side_js = tmp_path / "side_js"
    _write(
        side_js,
        {
            "examples/agent.ts": (
                "import { StateGraph } from '@langchain/langgraph';\n"
                "import { ToolNode } from '@langchain/langgraph/prebuilt';\n"
                "import { loadCfg } from './cfg.js';\n"
                "function loadLocal(env: Record<string, string>) {\n"
                "  if (!env.SIDE_JS_KEY) throw new Error('missing');\n"
                "  return env.SIDE_JS_KEY;\n"
                "}\n"
                "loadLocal(process.env);\n"
                "loadCfg(process.env);\n"
                "export const tn = new ToolNode([t1, t2]);\n"
                "export const g = new StateGraph<any>(s);\n"
            ),
            "examples/cfg.ts": (
                "export function loadCfg(env: Record<string, string>) {\n"
                "  if (!env.SIDE_CFG_KEY) throw new Error('missing');\n"
                "  return env.SIDE_CFG_KEY;\n"
                "}\n"
            ),
        },
    )
    [side_upload] = _walk(side_js, upload=True).agents
    assert side_upload.entry == "examples/agent.ts"
    assert "SIDE_JS_KEY" in side_upload.env_names
    assert side_upload.tools == 2
    [side_github] = _walk(side_js, upload=False).agents
    assert side_github.subfolder == "examples"
    assert {"SIDE_JS_KEY", "SIDE_CFG_KEY"} <= set(side_github.env_names)
    assert side_github.tools == 2

    # 6. describe_entry skips opposite-language symlinks before reading (partial stays False).
    py_with_js_sym = tmp_path / "py_with_js_sym"
    _write(
        py_with_js_sym,
        {
            "pyproject.toml": "[project]\nname = 'app'\n",
            "agent.py": GRAPH + "import os\nos.environ['PY_KEY']\n",
        },
    )
    os.symlink("/nonexistent/target.ts", py_with_js_sym / "web_link.ts")

    js_with_py_sym = tmp_path / "js_with_py_sym"
    _write(
        js_with_py_sym,
        {
            "package.json": json.dumps({"name": "web"}),
            "src/bot.ts": "export const k = process.env.JS_KEY;\n",
            "dist/bundle.js": "export const d = process.env.DIST_KEY;\n",
        },
    )
    os.symlink("/nonexistent/target.py", js_with_py_sym / "py_link.py")

    py_sym = describe_entry(py_with_js_sym, "agent.py", "", deadline=FOREVER)
    js_sym = describe_entry(js_with_py_sym, "src/bot.ts", "", deadline=FOREVER)
    assert py_sym is not None and py_sym.partial is False and py_sym.env_names == ("PY_KEY",)
    assert js_sym is not None and js_sym.partial is False and js_sym.env_names == ("JS_KEY",)


def test_mixed_repo_upload_ranks_python_agent_ahead_of_js_helper(
    tmp_path: Path,
) -> None:
    # 1. Root agent.py (sign="agent_py") beats nested web/src/lib/suggest.ts (bindTools framework).
    root_py = tmp_path / "root_py"
    _write(
        root_py,
        {
            "agent.py": CLIENT,
            "web/package.json": json.dumps({"name": "web"}),
            "web/src/lib/suggest.ts": (
                "import { ChatOpenAI } from '@langchain/openai';\n"
                "export const llm = new ChatOpenAI({}).bindTools([suggest]);\n"
            ),
        },
    )
    upload_res = _walk(root_py, upload=True)
    assert _entries(upload_res) == ["agent.py"]
    assert upload_res.upload_others == 1
    assert sorted(_entries(_walk(root_py, upload=False))) == [
        "agent.py",
        "web/src/lib/suggest.ts",
    ]

    # 2. backend/agent.py beats app/lib/suggest.ts even though "app" < "backend".
    mono = tmp_path / "mono"
    _write(
        mono,
        {
            "backend/pyproject.toml": "[project]\nname = 'be'\n",
            "backend/agent.py": GRAPH,
            "app/package.json": json.dumps({"name": "app"}),
            "app/lib/suggest.ts": (
                "import { createReactAgent } from '@langchain/langgraph/prebuilt';\n"
                "export const a = createReactAgent({ llm, tools: [] });\n"
            ),
        },
    )
    assert _entries(_walk(mono, upload=True)) == ["backend/agent.py"]

    # 3. Strong JS LangGraph agent still beats a weak Python model helper.
    js_primary = tmp_path / "js_primary"
    _write(
        js_primary,
        {
            "package.json": json.dumps({"main": "src/main.ts"}),
            "src/main.ts": (
                "import { StateGraph } from '@langchain/langgraph';\n"
                "export const g = new StateGraph<any>(s);\n"
            ),
            "backend/judge.py": CLIENT,
        },
    )
    assert _entries(_walk(js_primary, upload=True)) == ["src/main.ts"]


def test_unread_js_files_are_tracked_separately_from_python(tmp_path: Path) -> None:
    _write(
        tmp_path,
        {
            "agent.py": GRAPH,
            "web/big.js": "export const x = 1;\n" * 60_000,
        },
    )
    os.symlink("/nonexistent/link.ts", tmp_path / "web" / "link.ts")

    result = _walk(tmp_path)
    assert _entries(result) == ["agent.py"]
    assert result.unread_files == 0
    assert result.js_unread_files == 2


def test_langgraph_supervisor_and_swarm_js_entries_are_discovered(
    tmp_path: Path,
) -> None:
    _write(
        tmp_path,
        {
            "src/supervisor.ts": (
                "import { createSupervisor } from '@langchain/langgraph-supervisor';\n"
                "export const sup = createSupervisor({ agents: [], llm });\n"
            ),
            "src/swarm.ts": (
                "import { createSwarm } from '@langchain/langgraph-swarm';\n"
                "export const sw = createSwarm({ agents: [], defaultActiveAgent: 'a' });\n"
            ),
        },
    )

    result = _walk(tmp_path)
    by_entry = {agent.entry: agent for agent in result.agents}
    assert set(by_entry) == {"src/supervisor.ts", "src/swarm.ts"}
    for agent in by_entry.values():
        assert agent.sign == "framework"
        assert agent.builds == ("langgraph",)


SERVES_CHAT = (
    "from fastapi import FastAPI\n"
    "app = FastAPI()\n"
    "@app.post('/chat')\n"
    "def chat(message: dict):\n"
    "    return message\n"
)


def test_a_file_that_serves_wins_its_tie_over_a_shorter_path(tmp_path: Path) -> None:
    _write(
        tmp_path,
        {
            "requirements.txt": "openai\nfastapi\n",
            "main.py": "import server\n" + CLIENT,
            "server.py": "import main\n" + CLIENT + SERVES_CHAT,
        },
    )

    assert {agent.entry: agent.sign for agent in _walk(tmp_path).agents} == {
        "server.py": "client"
    }


def test_two_unconditional_model_clients_require_both_keys(tmp_path: Path) -> None:
    _write(
        tmp_path,
        {
            "agent.py": GRAPH + "from langchain_anthropic import ChatAnthropic\n"
            "from langchain_openai import ChatOpenAI\n"
            "planner = ChatAnthropic(model='m')\n"
            "executor = ChatOpenAI(model='m')\n",
        },
    )

    [agent] = _walk(tmp_path).agents
    described = describe_entry(tmp_path, "agent.py", "", deadline=FOREVER)

    expected = {"ANTHROPIC_API_KEY": "required", "OPENAI_API_KEY": "required"}
    assert _kinds(agent) == expected
    assert described is not None
    assert _kinds(described) == expected


def test_a_genai_client_beside_another_model_client_keeps_the_gemini_key_required(
    tmp_path: Path,
) -> None:
    _write(
        tmp_path,
        {
            "agent.py": GRAPH + "from google import genai\n"
            "from langchain_anthropic import ChatAnthropic\n"
            "genai.Client()\n"
            "ChatAnthropic(model='m')\n",
        },
    )

    [agent] = _walk(tmp_path).agents

    assert _kinds(agent) == {
        "ANTHROPIC_API_KEY": "required",
        "GEMINI_API_KEY": "required",
        "GOOGLE_API_KEY": "optional",
    }


def test_a_local_agents_package_holding_the_imported_submodule_is_not_the_sdk(
    tmp_path: Path,
) -> None:
    local = tmp_path / "local"
    sdk = tmp_path / "sdk"
    _write(
        local,
        {
            "main.py": "from agents.core import Agent\n" + GRAPH + "Agent(name='a')\n",
            "agents/__init__.py": "",
            "agents/core.py": "class Agent:\n    def __init__(self, name):\n        pass\n",
        },
    )
    _write(
        sdk,
        {
            "main.py": "from agents import Agent, Runner\n"
            "agent = Agent(name='a')\n"
            "Runner.run_sync(agent, 'hi')\n",
            "agents/researcher.py": "x = 1\n",
        },
    )

    shadowed = _agent(_walk(local), "main.py")
    real = _agent(_walk(sdk), "main.py")

    assert shadowed.builds == ("langgraph",)
    assert "OPENAI_API_KEY" not in shadowed.env_names
    assert real.builds == ("openai_agents",)
    assert _kinds(real) == {"OPENAI_API_KEY": "required"}


def test_a_package_json_moves_only_a_script_agents_folder(tmp_path: Path) -> None:
    _write(
        tmp_path,
        {
            "pyproject.toml": "[project]\nname = 'm'\n",
            "web/package.json": '{"name": "ui"}\n',
            "web/agent.py": GRAPH,
            "ui/package.json": '{"name": "ui", "dependencies": {"@openai/agents": "1"}}\n',
            "ui/agent.ts": 'import { Agent } from "@openai/agents";\n'
            'const a = new Agent({ name: "x" });\n',
        },
    )

    result = _walk(tmp_path)

    assert _agent(result, "web/agent.py").subfolder == ""
    assert _agent(result, "ui/agent.ts").subfolder == "ui"


@pytest.mark.parametrize(
    ("code", "kind"),
    [
        ("key = os.getenv('KEY')\nclient = Client(api_key=key)\n", "required"),
        (
            "key = os.getenv('KEY')\nif key:\n    client = Client(api_key=key)\n",
            "unclear",
        ),
        (
            (
                "key = os.getenv('KEY')\ntry:\n    client = Client(api_key=key)\n"
                "except Exception:\n    client = None\n"
            ),
            "unclear",
        ),
        (
            (
                "key = os.getenv('KEY')\nif mode:\n    pass\n"
                "else:\n    client = Client(api_key=key)\n"
            ),
            "unclear",
        ),
        ("key = os.getenv('KEY', '')\nclient = Client(api_key=key)\n", "optional"),
    ],
)
def test_a_bound_read_passed_as_a_key_is_required_only_from_the_same_block(
    tmp_path: Path, code: str, kind: str
) -> None:
    _write(tmp_path, {"agent.py": GRAPH + "import os\n" + code})

    [agent] = _walk(tmp_path).agents

    assert _kinds(agent) == {"KEY": kind}


def test_base_settings_honour_v1_env_alias_choices_and_an_inherited_prefix(
    tmp_path: Path,
) -> None:
    _write(
        tmp_path,
        {
            "settings.py": "from pydantic import AliasChoices, BaseSettings, Field\n"
            "class Settings(BaseSettings):\n"
            "    api_key: str = Field(..., env='LLM_KEY')\n"
            "    region: str = Field('us', env=['REGION', 'AWS_REGION'])\n"
            "    token: str = Field(\n"
            "        validation_alias=AliasChoices('SLACK_BOT_TOKEN', 'SLACK_TOKEN')\n"
            "    )\n"
            "    class Config:\n"
            "        env_prefix = 'APP_'\n"
            "class FeatureSettings(Settings):\n"
            "    flag: bool\n",
            "agent.py": GRAPH + "from settings import Settings\n",
        },
    )

    [agent] = _walk(tmp_path).agents

    assert _kinds(agent) == {"APP_FLAG": "required", "LLM_KEY": "required"}


def test_base_settings_fields_are_required_optional_or_aliased(tmp_path: Path) -> None:
    _write(
        tmp_path,
        {
            "settings.py": "from pydantic import Field\n"
            "from pydantic_settings import BaseSettings\n"
            "class Settings(BaseSettings):\n"
            "    openai_api_key: str\n"
            "    anthropic_api_key: str | None = None\n"
            "    db_url: str = Field(alias='DATABASE_URL')\n"
            "    port: int = 8000\n",
            "agent.py": GRAPH
            + "from settings import Settings\nsettings = Settings()\n",
        },
    )

    [agent] = _walk(tmp_path).agents

    assert _kinds(agent) == {
        "ANTHROPIC_API_KEY": "optional",
        "DATABASE_URL": "required",
        "OPENAI_API_KEY": "required",
        "PORT": "optional",
    }


AI_SDK_PACKAGE = '{"name": "x", "dependencies": {"ai": "4", "@ai-sdk/openai": "1"}}\n'


def test_a_provider_instance_given_its_key_implies_no_provider_key(
    tmp_path: Path,
) -> None:
    keyed = tmp_path / "keyed"
    default = tmp_path / "default"
    run = (
        'import { generateText } from "ai";\n'
        "export async function run() {\n"
        '  return generateText({ model: openai("gpt-4o"), tools: {}, prompt: "x" });\n'
        "}\n"
    )
    _write(
        keyed,
        {
            "package.json": AI_SDK_PACKAGE,
            "agent.ts": 'import { createOpenAI } from "@ai-sdk/openai";\n'
            'const openai = createOpenAI({ apiKey: process.env.GATEWAY_KEY ?? "" });\n'
            + run,
        },
    )
    _write(
        default,
        {
            "package.json": AI_SDK_PACKAGE,
            "agent.ts": 'import { openai } from "@ai-sdk/openai";\n' + run,
        },
    )

    [own_key] = _walk(keyed).agents
    [sdk_key] = _walk(default).agents

    assert _kinds(own_key) == {"GATEWAY_KEY": "optional"}
    assert _kinds(sdk_key) == {"OPENAI_API_KEY": "required"}


def test_a_claude_agent_sdk_query_with_an_object_is_found(tmp_path: Path) -> None:
    _write(
        tmp_path,
        {
            "package.json": '{"name": "x", "dependencies": '
            '{"@anthropic-ai/claude-agent-sdk": "1"}}\n',
            "agent.ts": 'import { query } from "@anthropic-ai/claude-agent-sdk";\n'
            'for await (const message of query({ prompt: "hi" })) {\n'
            "  console.log(message);\n"
            "}\n",
        },
    )

    [agent] = _walk(tmp_path).agents

    assert agent.builds == ("claude_agent_sdk",)
    assert _kinds(agent) == {"ANTHROPIC_API_KEY": "required"}


@pytest.mark.parametrize(
    ("options", "found"),
    [("", False), (", maxSteps: 5", True), (", tools: { search }", True)],
)
def test_a_route_calling_generate_text_is_an_agent_only_with_an_agent_signal(
    tmp_path: Path, options: str, found: bool
) -> None:
    _write(
        tmp_path,
        {
            "package.json": AI_SDK_PACKAGE,
            "app/route.ts": 'import { openai } from "@ai-sdk/openai";\n'
            'import { generateText } from "ai";\n'
            "export async function POST(req: Request) {\n"
            '  const { text } = await generateText({ model: openai("gpt-4o"), '
            f'prompt: "x"{options} }});\n'
            "  return Response.json({ text });\n"
            "}\n",
        },
    )

    assert _entries(_walk(tmp_path)) == (["app/route.ts"] if found else [])


def test_vercel_ai_and_openai_agents_scripts_are_found(tmp_path: Path) -> None:
    _write(
        tmp_path,
        {
            "vercel/package.json": AI_SDK_PACKAGE,
            "vercel/agent.ts": 'import { openai } from "@ai-sdk/openai";\n'
            'import { ToolLoopAgent } from "ai";\n'
            'export const agent = new ToolLoopAgent({ model: openai("gpt-4o") });\n',
            "openai/package.json": '{"name": "o", "dependencies": {"@openai/agents": "1"}}\n',
            "openai/agent.ts": 'import { Agent, run } from "@openai/agents";\n'
            'const agent = new Agent({ name: "a", instructions: "x" });\n',
        },
    )

    result = _walk(tmp_path)

    assert _agent(result, "vercel/agent.ts").builds == ("vercel_ai",)
    assert _agent(result, "openai/agent.ts").builds == ("openai_agents",)


WORKFLOW = (
    "from workflows import Workflow, step\n"
    "class Flow(Workflow):\n"
    "    @step\n"
    "    async def run(self, ev):\n"
    "        return ev\n"
    "flow = Flow()\n"
)


@pytest.mark.parametrize(
    ("files", "builds"),
    [
        ({}, None),
        ({"requirements.txt": "llama-index-workflows==1.0\n"}, ("llama_index",)),
        (
            {
                "pyproject.toml": "[project]\nname = 'm'\ndependencies = ['llama-index']\n"
            },
            ("llama_index",),
        ),
    ],
)
def test_a_workflows_import_is_llama_index_only_when_the_repo_declares_it(
    tmp_path: Path, files: dict[str, str], builds: tuple[str, ...] | None
) -> None:
    _write(tmp_path, {**files, "app/main.py": WORKFLOW})

    result = _walk(tmp_path)

    if builds is None:
        assert _entries(result) == []
    else:
        assert _agent(result, "app/main.py").builds == builds


def test_the_config_walk_reaches_a_module_whatever_the_import_order(
    tmp_path: Path,
) -> None:
    entry = GRAPH + "from app.core import a_mod\nfrom app.core import b_mod\n"
    _write(
        tmp_path,
        {
            "pyproject.toml": "[project]\nname = 'm'\n",
            "app/__init__.py": "",
            "app/core/__init__.py": "",
            "app/core/a_mod.py": "from app.core import d\n",
            "app/core/b_mod.py": "from app.core import c\n",
            "app/core/c.py": "from app.core import d\n",
            "app/core/d.py": "from app.core import e\n",
            "app/core/e.py": "import os\nE_SECRET = os.environ['E_SECRET']\n",
            "app/agents/__init__.py": "",
            "app/agents/a/__init__.py": "",
            "app/agents/a/agent.py": entry,
            "app/agents/b/__init__.py": "",
            "app/agents/b/agent.py": entry,
        },
    )

    result = _walk(tmp_path)

    for entry_path in ("app/agents/a/agent.py", "app/agents/b/agent.py"):
        assert _kinds(_agent(result, entry_path)) == {"E_SECRET": "required"}


def test_script_throw_guards_are_found_in_one_pass() -> None:
    from fi.alk.harness import js_scan

    base_header = (
        "const key = process.env.SERVICE_KEY;\n"
        "if (!key) {\n"
        "  throw new Error('x');\n"
        "}\n"
    )
    data1 = (
        base_header
        + "".join(f"const k{index} = process.env.OTHER_KEY;\n" for index in range(1_000))
    ).encode()
    data2 = (
        base_header
        + "".join(f"const k{index} = process.env.OTHER_KEY;\n" for index in range(2_000))
    ).encode()

    w1 = fd._Work(scan_walk._FILE_WORK)
    w2 = fd._Work(scan_walk._FILE_WORK)
    start = time.monotonic()
    res1 = js_scan.scan_js_file(data1, work=w1)
    res2 = js_scan.scan_js_file(data2, work=w2)
    reads = scan_walk._script_reads(data2)
    elapsed = time.monotonic() - start

    assert elapsed < 1.0
    assert w2.spent <= 40 * len(data2)
    assert w2.spent / max(w1.spent, 1) < 2.5
    kinds1 = {name: kind for name, kind, _ in res1.env_reads}
    kinds2 = {name: kind for name, kind, _ in res2.env_reads}
    assert kinds1["SERVICE_KEY"] == "required"
    assert kinds1["OTHER_KEY"] == "unclear"
    assert kinds2["SERVICE_KEY"] == "required"
    assert kinds2["OTHER_KEY"] == "unclear"
    assert reads["SERVICE_KEY"][0] == "required"
    assert reads["OTHER_KEY"][0] == "unclear"


def test_zod_env_schemas_count_and_tool_schemas_do_not(tmp_path: Path) -> None:
    _write(
        tmp_path,
        {
            "package.json": '{"name": "x", "dependencies": {"@openai/agents": "1"}}\n',
            "agent.ts": 'import { Agent } from "@openai/agents";\n'
            'import { z } from "zod";\n'
            'const region = process.env.REGION ? process.env.REGION : "us";\n'
            "const envSchema = z.object({\n"
            "  DATABASE_URL: z.string(),\n"
            "  LOG_LEVEL: z\n"
            "    .string()\n"
            "    .optional(),\n"
            "});\n"
            "envSchema.parse(process.env);\n"
            "const params = z.object({\n"
            "  CITY_NAME: z.string(),\n"
            "});\n"
            'const agent = new Agent({ name: "a" });\n',
        },
    )

    [agent] = _walk(tmp_path).agents

    assert _kinds(agent) == {
        "DATABASE_URL": "required",
        "LOG_LEVEL": "optional",
        "OPENAI_API_KEY": "required",
        "REGION": "optional",
    }


def test_a_script_presence_check_is_optional_and_a_guarded_binding_required(
    tmp_path: Path,
) -> None:
    _write(
        tmp_path,
        {
            "package.json": '{"name": "x", "dependencies": {"@openai/agents": "1"}}\n',
            "agent.ts": 'import { Agent } from "@openai/agents";\n'
            'if (process.env.DEBUG_MODE) console.log("x");\n'
            "const key = process.env.SERVICE_KEY;\n"
            "if (!key) {\n"
            '  throw new Error("missing");\n'
            "}\n"
            'const agent = new Agent({ name: "a" });\n',
        },
    )

    [agent] = _walk(tmp_path).agents

    assert _kinds(agent) == {
        "DEBUG_MODE": "optional",
        "OPENAI_API_KEY": "required",
        "SERVICE_KEY": "required",
    }


@pytest.mark.parametrize(
    ("main", "framework"),
    [
        (
            (
                "import asyncio\n"
                "from browser_use import Agent\n"
                "from langchain_openai import ChatOpenAI\n"
                "async def main():\n"
                "    agent = Agent(task='x', llm=ChatOpenAI(model='gpt-4o'))\n"
                "    await agent.run()\n"
                "asyncio.run(main())\n"
            ),
            "browser_use",
        ),
        (
            (
                "from mcp_agent.app import MCPApp\n"
                "from mcp_agent.agents.agent import Agent\n"
                "app = MCPApp(name='x')\n"
                "agent = Agent(name='f', server_names=['fetch'])\n"
            ),
            "mcp_agent",
        ),
    ],
)
def test_browser_use_and_mcp_agent_entries_are_found(
    tmp_path: Path, main: str, framework: str
) -> None:
    _write(tmp_path, {"main.py": main})

    assert _agent(_walk(tmp_path), "main.py").builds == (framework,)


@pytest.mark.parametrize(
    "imports",
    ["", "from openai.types.chat import ChatCompletionMessageParam\n"],
    ids=["plain", "provider_types"],
)
def test_an_agent_data_model_is_not_an_agent(tmp_path: Path, imports: str) -> None:
    _write(
        tmp_path,
        {
            "app/graph.py": GRAPH,
            "app/models/agent.py": imports + "from pydantic import BaseModel\n"
            "class Agent(BaseModel):\n"
            "    id: str\n",
        },
    )

    assert _entries(_walk(tmp_path)) == ["app/graph.py"]


def test_a_pop_of_the_environment_is_a_read(tmp_path: Path) -> None:
    _write(
        tmp_path,
        {
            "agent.py": GRAPH + "import os\n"
            "secret = os.environ.pop('SECRET_KEY')\n"
            "mode = os.environ.pop('APP_MODE', 'dev')\n",
        },
    )

    [agent] = _walk(tmp_path).agents

    assert _kinds(agent) == {"APP_MODE": "optional", "SECRET_KEY": "required"}


@pytest.mark.parametrize(
    "code",
    [
        (
            "def get_tracer():\n"
            "    key = os.getenv('OPT_KEY')\n"
            "    if not key:\n"
            "        return None\n"
            "    return Client(api_key=key)\n"
        ),
        "key = os.getenv('OPT_KEY')\nclient = Client(api_key=key) if key else None\n",
        (
            "key = os.getenv('OPT_KEY')\n"
            "if not key:\n"
            "    key = 'fallback'\n"
            "client = Client(api_key=key)\n"
        ),
        (
            "def build(dry):\n"
            "    key = os.getenv('OPT_KEY')\n"
            "    if dry:\n"
            "        return None\n"
            "    return Client(api_key=key)\n"
        ),
    ],
    ids=["early_return", "ternary", "fallback", "after_early_return"],
)
def test_a_bound_read_checked_before_it_is_passed_as_a_key_is_not_required(
    tmp_path: Path, code: str
) -> None:
    _write(tmp_path, {"agent.py": GRAPH + "import os\n" + code})

    [agent] = _walk(tmp_path).agents

    assert _kinds(agent)["OPT_KEY"] != "required"


@pytest.mark.parametrize("worker", ["agent.ts", "a_worker.ts"])
def test_a_script_graph_named_by_id_from_python_does_not_stop_the_walk(
    tmp_path: Path, worker: str
) -> None:
    _write(
        tmp_path,
        {
            worker: "export const graph = {};\n",
            "langgraph.json": json.dumps(
                {
                    "graphs": {
                        "worker": f"./{worker}:graph",
                        "supervisor": "./supervisor.py:graph",
                    }
                }
            ),
            "supervisor.py": "from deepagents import create_deep_agent\n"
            'SUBS = [{"name": "worker", "graph_id": "worker"}]\n'
            "graph = create_deep_agent(subagents=SUBS)\n",
        },
    )

    result = _walk(tmp_path)

    assert result.stopped == ""
    assert "supervisor.py" in _entries(result)


@pytest.mark.parametrize(
    "pyproject",
    ['tool = "not-a-table"\n', "a = " + "[" * 2_000 + "]" * 2_000 + "\n"],
    ids=["tool_not_a_table", "deep_nesting"],
)
def test_a_hostile_pyproject_does_not_stop_the_walk(
    tmp_path: Path, pyproject: str
) -> None:
    _write(tmp_path, {"pyproject.toml": pyproject, "agent.py": GRAPH})

    result = _walk(tmp_path)

    assert result.stopped == ""
    assert _entries(result) == ["agent.py"]


def test_a_deeply_nested_package_json_keeps_the_script_agent(tmp_path: Path) -> None:
    _write(
        tmp_path,
        {
            "package.json": "[" * 3_000 + "]" * 3_000,
            "agent.ts": 'import { Agent } from "@openai/agents";\n'
            'export const a = new Agent({ name: "a" });\n',
        },
    )

    result = _walk(tmp_path)

    assert result.stopped == ""
    assert _entries(result) == ["agent.ts"]
    assert fd.detect_framework(tmp_path, raise_faults=True) == {
        "name": "unknown",
        "version": None,
    }


def test_a_linked_agents_package_is_never_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outside = tmp_path / "outside"
    _write(outside, {"__init__.py": "class Agent:\n    pass\n"})
    repo = tmp_path / "repo"
    _write(repo, {"main.py": "from agents import Agent\nAgent(name='a')\n"})
    (repo / "agents").symlink_to(outside, target_is_directory=True)
    opened: list[Path] = []

    def spy(real: Callable[[str, int], bytes]) -> Callable[[str, int], bytes]:
        def read(path: str, limit: int) -> bytes:
            opened.append(Path(path).resolve())
            return real(path, limit)

        return read

    monkeypatch.setattr(fd, "_read_file", spy(fd._read_file))
    monkeypatch.setattr(scan_walk, "_read_file", spy(scan_walk._read_file))

    fd.detect_framework(repo)
    _walk(repo)

    assert not any(path.is_relative_to(outside.resolve()) for path in opened)


def test_a_link_in_the_agents_package_tells_nothing_about_its_target(
    tmp_path: Path,
) -> None:
    outside = tmp_path / "outside"
    _write(outside, {"exists.py": "x = 1\n"})
    there = tmp_path / "there"
    missing = tmp_path / "missing"
    for repo in (there, missing):
        _write(repo, {"agents/__init__.py": ""})
    (there / "agents" / "core.py").symlink_to(outside / "exists.py")
    (missing / "agents" / "core.py").symlink_to(outside / "missing.py")

    assert fd._local_agents_shadows_sdk(there) is True
    assert fd._local_agents_shadows_sdk(missing) is True


def test_a_script_graph_through_a_linked_folder_is_not_listed(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    _write(outside, {"graph.ts": "export const graph = {};\n"})
    repo = tmp_path / "repo"
    _write(
        repo,
        {"langgraph.json": json.dumps({"graphs": {"a": "./linked/graph.ts:graph"}})},
    )
    (repo / "linked").symlink_to(outside, target_is_directory=True)

    assert _entries(_walk(repo)) == []


@pytest.mark.parametrize(
    "payload",
    [
        "const key = process.env.SERVICE_KEY;\nif (!a)" + "\n" * 20_000 + "x",
        "if (!process.env.SERVICE_KEY)" + "\n" * 20_000 + "x",
        "if (!process.env.SERVICE_KEY) {" + " " * 20_000 + "x",
    ],
    ids=["guard", "throws", "brace"],
)
def test_script_reads_stay_linear_on_a_long_run_of_blanks(payload: str) -> None:
    start = time.monotonic()
    reads = scan_walk._script_reads(payload.encode())
    elapsed = time.monotonic() - start

    assert "SERVICE_KEY" in reads
    assert elapsed < 1.0


def test_the_config_search_checks_the_result_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hubs = {
        f"lib/h{h:02d}.py": "".join(
            f"from lib import l{h:02d}_{n:02d}\n" for n in range(20)
        )
        for h in range(60)
    }
    leaves = {
        f"lib/l{h:02d}_{n:02d}.py": "import os\nos.getenv('K')\n"
        for h in range(60)
        for n in range(20)
    }
    _write(
        tmp_path,
        {
            "pyproject.toml": "[project]\nname = 'm'\n",
            "lib/__init__.py": "",
            "a/agent.py": GRAPH
            + "".join(f"from lib import h{h:02d}\n" for h in range(60)),
            "b/agent.py": GRAPH,
            **hubs,
            **leaves,
        },
    )
    now = [0.0]
    walk = scan_walk._Walk(tmp_path, deadline=10.0, clock=lambda: now[0])
    walk.run()
    assert walk.stopped == ""
    steps = [0]
    real_config = scan_walk._Walk._config_modules
    real_imported = scan_walk._Walk._imported
    searching = [False]

    def config_modules(self: scan_walk._Walk, entry: str, subfolder: str) -> list[str]:
        searching[0] = True
        try:
            return real_config(self, entry, subfolder)
        finally:
            searching[0] = False

    def imported(self: scan_walk._Walk, path: str) -> tuple[str, ...]:
        if searching[0]:
            steps[0] += 1
            if steps[0] == 5:
                now[0] = 10_000.0
        return real_imported(self, path)

    monkeypatch.setattr(scan_walk._Walk, "_config_modules", config_modules)
    monkeypatch.setattr(scan_walk._Walk, "_imported", imported)

    with pytest.raises(scan_walk._ResultOutOfTime):
        walk.result(upload=False)

    assert steps[0] == 5


def test_the_config_search_keeps_to_its_file_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    modules = {
        f"lib/m{index}.py": f"import os\nos.environ['M{index}_KEY']\n"
        for index in range(6)
    }
    _write(
        tmp_path,
        {
            "pyproject.toml": "[project]\nname = 'm'\n",
            "lib/__init__.py": "",
            "a/agent.py": GRAPH
            + "".join(f"from lib import m{index}\n" for index in range(6)),
            "b/agent.py": GRAPH,
            **modules,
        },
    )
    uncapped = _kinds(_agent(_walk(tmp_path), "a/agent.py"))
    monkeypatch.setattr(scan_walk, "_CONFIG_FILES", 3)
    capped = _kinds(_agent(_walk(tmp_path), "a/agent.py"))

    assert sorted(name for name in uncapped if name.startswith("M")) == [
        f"M{index}_KEY" for index in range(6)
    ]
    assert 1 <= len([name for name in capped if name.startswith("M")]) <= 2


def test_a_package_json_read_counts_against_the_walks_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    padding = " " * 10_000
    _write(
        tmp_path,
        {
            "p1/package.json": f'{{"name": "app1"}}{padding}\n',
            "p1/a.ts": 'import { Agent } from "@openai/agents";\nnew Agent({ name: "a" });\n',
        },
    )
    monkeypatch.setattr(scan_walk, "_MAX_BYTES", 5_000)

    walk = scan_walk._Walk(tmp_path, deadline=FOREVER, clock=lambda: 0.0)
    walk.run()

    assert walk.stopped == "limit"


def test_the_descriptions_manifest_reads_count_against_its_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(
        tmp_path,
        {
            "requirements.txt": "# " + "x" * 20_000 + "\n",
            **{
                f"app/m{index:02d}.py": "from workflows import Workflow\nWorkflow()\n"
                for index in range(10)
            },
        },
    )
    read: list[str] = []
    real = fd._read_file

    def spy(path: str, limit: int) -> bytes:
        read.append(os.path.basename(path))
        return real(path, limit)

    monkeypatch.setattr(fd, "_read_file", spy)
    monkeypatch.setattr(scan_walk, "_DESCRIBE_BYTES", 4_096)

    described = describe_entry(tmp_path, "app/m00.py", "app", deadline=FOREVER)

    assert described is not None
    assert described.partial is True
    assert read.count("requirements.txt") <= 1


def test_script_guards_read_negation_undefined_and_a_log_before_the_exit(
    tmp_path: Path,
) -> None:
    _write(
        tmp_path,
        {
            "web/agent.ts": "if (!process.env.FEATURE_FLAG || other) return;\n"
            "if (!process.env.LOGGED_KEY) {\n"
            '  console.error("missing LOGGED_KEY");\n'
            "  process.exit(1);\n"
            "}\n"
            "if (process.env.UNDEF_KEY === undefined) {\n"
            '  throw new Error("missing UNDEF_KEY");\n'
            "}\n"
            "const typedKey: string | undefined = process.env.TYPED_KEY;\n"
            "if (!typedKey) {\n"
            '  throw new Error("missing TYPED_KEY");\n'
            "}\n"
            "const bound = process.env.BOUND_KEY;\n"
            "if (!bound) {\n"
            '  logger.error("missing");\n'
            '  throw new Error("missing");\n'
            "}\n"
            "function optionalFeature() {\n"
            "  const key = process.env.OPTIONAL_KEY;\n"
            "  if (key) return key;\n"
            "}\n"
            "function requiredFeature() {\n"
            "  const key = process.env.REQUIRED_KEY;\n"
            '  if (!key) throw new Error("missing");\n'
            "}\n"
            "const g = globalThis.process.env.GLOBAL_KEY;\n",
        },
    )

    described = describe_entry(tmp_path, "web/agent.ts", "web", deadline=FOREVER)

    assert described is not None
    assert _kinds(described) == {
        "BOUND_KEY": "required",
        "FEATURE_FLAG": "unclear",
        "GLOBAL_KEY": "unclear",
        "LOGGED_KEY": "required",
        "OPTIONAL_KEY": "unclear",
        "REQUIRED_KEY": "required",
        "TYPED_KEY": "required",
        "UNDEF_KEY": "required",
    }


@pytest.mark.parametrize(
    ("code", "name"),
    [
        (
            (
                "const geminiKey = process.env.GEMINI_API_KEY;\n"
                "const openaiKey = process.env.OPENAI_API_KEY;\n"
                "if (!geminiKey && !openaiKey) {\n"
                '  throw new Error("Set one");\n'
                "}\n"
            ),
            "GEMINI_API_KEY",
        ),
        (
            (
                "const key = process.env.CUSTOM_KEY;\n"
                'if (!key && process.env.MODE === "prod") {\n'
                '  throw new Error("missing");\n'
                "}\n"
            ),
            "CUSTOM_KEY",
        ),
        (
            (
                'if (!process.env.CUSTOM_KEY && process.env.MODE === "prod") {\n'
                '  throw new Error("missing");\n'
                "}\n"
            ),
            "CUSTOM_KEY",
        ),
    ],
    ids=["either_key", "bound_and_mode", "direct_and_mode"],
)
def test_a_script_guard_joined_with_another_test_does_not_require_the_name(
    code: str, name: str
) -> None:
    reads = scan_walk._script_reads(code.encode())

    assert reads[name][0] != "required"


def test_type_imports_and_comments_are_not_script_agents(tmp_path: Path) -> None:
    _write(
        tmp_path,
        {
            "package.json": json.dumps(
                {
                    "name": "app",
                    "dependencies": {
                        "@langchain/langgraph": "1",
                        "@livekit/agents": "1",
                        "@openai/agents": "1",
                    },
                }
            ),
            "types.ts": 'import type { StateGraph } from "@langchain/langgraph";\n'
            'import type { AgentSession } from "@livekit/agents";\n'
            "export interface Wrapper {\n"
            "  graph: StateGraph<unknown>;\n"
            "  session: AgentSession;\n"
            "}\n",
            "commented.ts": '// import { Agent } from "@openai/agents";\n'
            '/* const agent = new Agent({ name: "old" }); */\n'
            'export const url = "https://example.com";\n',
        },
    )

    assert _entries(_walk(tmp_path)) == []


def test_a_zod_schema_with_a_paren_in_a_string_keeps_its_later_fields() -> None:
    code = (
        'import { z } from "zod";\n'
        "const envSchema = z.object({\n"
        '  API_URL: z.string().describe("API URL :)"),\n'
        "  SECRET_KEY: z.string(),\n"
        "});\n"
        "envSchema.parse(process.env);\n"
    )

    reads = scan_walk._script_reads(code.encode())

    assert reads["API_URL"][0] == "required"
    assert reads["SECRET_KEY"][0] == "required"


def test_a_create_env_runtime_read_takes_its_schema_kind() -> None:
    code = (
        'import { createEnv } from "@t3-oss/env-nextjs";\n'
        'import { z } from "zod";\n'
        "export const env = createEnv({\n"
        "  server: {\n"
        "    DATABASE_URL: z.string().min(1),\n"
        "    OPTIONAL_FLAG: z.string().optional(),\n"
        "  },\n"
        "  runtimeEnv: {\n"
        "    DATABASE_URL: process.env.DATABASE_URL,\n"
        "    OPTIONAL_FLAG: process.env.OPTIONAL_FLAG,\n"
        "  },\n"
        "});\n"
    )

    reads = scan_walk._script_reads(code.encode())

    assert reads["DATABASE_URL"][0] == "required"
    assert reads["OPTIONAL_FLAG"][0] == "optional"


@pytest.mark.parametrize(
    ("code", "keys"),
    [
        (
            (
                'import { createOpenAI } from "@ai-sdk/openai";\n'
                'const apiKey = process.env.GATEWAY_KEY ?? "";\n'
                "const openai = createOpenAI({ apiKey });\n"
                'const model = openai("gpt-4o");\n'
            ),
            set(),
        ),
        (
            (
                'import Anthropic from "@anthropic-ai/sdk";\n'
                "const client = new Anthropic({\n"
                "  baseURL: url(region()),\n"
                "  apiKey: process.env.LLM_KEY,\n"
                "});\n"
            ),
            set(),
        ),
        (
            (
                'import { GoogleGenerativeAI } from "@google/generative-ai";\n'
                "const genAI = new GoogleGenerativeAI(process.env.GOOGLE_API_KEY!);\n"
            ),
            set(),
        ),
        (
            (
                'import OpenAI from "openai";\n'
                "const custom = new OpenAI({ apiKey: process.env.CUSTOM_KEY });\n"
                "const fallback = new OpenAI();\n"
            ),
            {"OPENAI_API_KEY"},
        ),
    ],
    ids=["shorthand", "nested_call", "positional", "second_call"],
)
def test_script_implied_keys_read_every_call_and_its_whole_arguments(
    code: str, keys: set[str]
) -> None:
    text = scan_walk._script_code(code)

    found, _ = scan_walk._script_implied_keys(text, scan_walk._script_imports(text))

    assert found == keys


def test_a_vercel_experimental_agent_is_found_without_a_text_call() -> None:
    code = (
        'import { Experimental_Agent } from "ai";\n'
        'import { openai } from "@ai-sdk/openai";\n'
        'export const agent = new Experimental_Agent({ model: openai("gpt-4o") });\n'
    )

    facts = scan_walk._script_facts(code.encode())

    assert [name for name, _ in facts.builds] == ["vercel_ai"]


def test_base_settings_read_classvars_annotated_fields_aliases_and_prefixes() -> None:
    code = (
        "from typing import Annotated, ClassVar\n"
        "from pydantic import AliasChoices, Field\n"
        "from pydantic_settings import BaseSettings, SettingsConfigDict\n"
        "PREFIX = 'DYN_'\n"
        "class BaseAppSettings(BaseSettings):\n"
        "    model_config: ClassVar[SettingsConfigDict] = SettingsConfigDict(env_prefix='APP_')\n"
        "    INTERNAL_TAG: ClassVar[str]\n"
        "    api_key: Annotated[str, Field(alias='OPENAI_API_KEY')]\n"
        "    port: Annotated[int, Field(default=8000)]\n"
        "    choice: Annotated[str, Field(validation_alias=AliasChoices('A', 'B'))]\n"
        "    ordered: str = Field(alias='WRONG_NAME', validation_alias='RIGHT_NAME')\n"
        "class UnprefixedSettings(BaseAppSettings):\n"
        "    model_config = SettingsConfigDict(env_prefix='')\n"
        "    direct_key: str\n"
        "class DynamicSettings(BaseSettings):\n"
        "    model_config = SettingsConfigDict(env_prefix=PREFIX)\n"
        "    dyn_secret: str\n"
        "    named: str = Field(alias='NAMED_SECRET')\n"
        "class DynamicChildSettings(DynamicSettings):\n"
        "    child_secret: str\n"
    )

    reads = scan_walk._python_env_reads(code.encode())

    assert reads is not None
    assert {name: kind for name, (kind, _) in reads.items()} == {
        "APP_PORT": "optional",
        "DIRECT_KEY": "required",
        "NAMED_SECRET": "required",
        "OPENAI_API_KEY": "required",
        "RIGHT_NAME": "required",
    }


def test_a_settings_subclass_is_read_only_when_its_base_may_be_base_settings() -> None:
    imported = (
        "from core.settings import AppSettings\n"
        "class FeatureSettings(AppSettings):\n"
        "    feature_api_key: str\n"
    )
    local = (
        "from pydantic import BaseModel\n"
        "class BaseWidgetSettings(BaseModel):\n"
        "    theme: str\n"
        "class UserWidgetSettings(BaseWidgetSettings):\n"
        "    locale: str\n"
    )

    from_import = scan_walk._python_env_reads(imported.encode())
    from_local = scan_walk._python_env_reads(local.encode())

    assert from_import is not None and from_import["FEATURE_API_KEY"][0] == "required"
    assert from_local == {}


def test_a_local_base_model_settings_class_keeps_the_files_plain_env_reads() -> None:
    code = (
        "import os\n"
        "from pydantic import BaseModel\n"
        "class BaseWidgetSettings(BaseModel):\n"
        "    theme: str\n"
        "class UserWidgetSettings(BaseWidgetSettings):\n"
        "    locale: str\n"
        "REAL_ENV = os.getenv('REAL_ENV', 'x')\n"
    )

    facts = scan_walk._python_facts(code.encode(), frozenset())

    assert {name for name, *_ in facts.env_reads} == {"REAL_ENV"}
    assert facts.env_reads == (("REAL_ENV", "optional", 7),)


@pytest.mark.parametrize(
    ("config", "key"),
    [
        (
            (
                "from smolagents import OpenAIServerModel\n"
                "def get_model():\n"
                '    return OpenAIServerModel(model_id="gpt-4o")\n'
            ),
            "OPENAI_API_KEY",
        ),
        (
            (
                "from agno.models.openai import OpenAIChat\n"
                "def get_model():\n"
                '    return OpenAIChat(id="gpt-4o")\n'
            ),
            "OPENAI_API_KEY",
        ),
        (
            (
                "from langchain_google_genai import GoogleGenerativeAI\n"
                "def get_model():\n"
                '    return GoogleGenerativeAI(model="gemini-pro")\n'
            ),
            "GOOGLE_API_KEY",
        ),
    ],
    ids=["smolagents", "agno", "langchain_google"],
)
def test_a_model_key_in_an_imported_config_module_reaches_the_agent(
    tmp_path: Path, config: str, key: str
) -> None:
    _write(
        tmp_path,
        {
            "pyproject.toml": '[project]\nname = "demo"\n',
            "shared/__init__.py": "",
            "shared/config.py": config,
            "agents/a/agent.py": GRAPH + "from shared.config import get_model\n",
            "agents/b/agent.py": GRAPH,
        },
    )

    agent = _agent(_walk(tmp_path), "agents/a/agent.py")

    assert _kinds(agent).get(key) == "required"


@pytest.mark.parametrize(
    ("code", "key"),
    [
        (
            (
                "import os\n"
                "from langchain_openai import ChatOpenAI\n"
                'llm = ChatOpenAI(openai_api_key=os.getenv("LLM_KEY"))\n'
            ),
            "OPENAI_API_KEY",
        ),
        (
            (
                "import os\n"
                "from langchain_anthropic import ChatAnthropic\n"
                'llm = ChatAnthropic(anthropic_api_key=os.environ["CLAUDE_KEY"])\n'
            ),
            "ANTHROPIC_API_KEY",
        ),
        (
            (
                "import os\n"
                "from langchain_groq import ChatGroq\n"
                'llm = ChatGroq(groq_api_key=os.environ["CUSTOM_KEY"])\n'
            ),
            "GROQ_API_KEY",
        ),
        ("from openai import OpenAI\nclient = OpenAI(**cfg)\n", "OPENAI_API_KEY"),
    ],
    ids=["openai_prefixed", "anthropic_prefixed", "groq_prefixed", "spread"],
)
def test_a_prefixed_key_argument_or_a_spread_implies_no_model_key(
    tmp_path: Path, code: str, key: str
) -> None:
    _write(tmp_path, {"agent.py": GRAPH + code})

    [agent] = _walk(tmp_path).agents

    assert key not in agent.env_names


def test_a_listed_script_agent_keeps_a_python_helper_in_another_folder(
    tmp_path: Path,
) -> None:
    _write(
        tmp_path,
        {
            "web/src/agent.ts": "import { createReactAgent } from '@langchain/langgraph/prebuilt';\n"
            "export const agent = createReactAgent({ llm, tools: [] });\n",
            "backend/judge.py": "from langchain_openai import ChatOpenAI\n"
            "def judge(x):\n"
            "    return ChatOpenAI().invoke(x)\n",
        },
    )

    assert "backend/judge.py" in _entries(_walk(tmp_path))


@pytest.mark.parametrize("tomllib", [True, False], ids=["tomllib", "no_tomllib"])
def test_a_python_sdk_root_drops_its_own_python_rows_but_not_a_script_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tomllib: bool
) -> None:
    if not tomllib:
        monkeypatch.setattr(scan_walk, "_tomllib", None)
    _write(
        tmp_path,
        {
            "pyproject.toml": '[project]\nname = "litellm"\n',
            "agent.py": GRAPH,
            "web/package.json": json.dumps(
                {"name": "my-agent-web", "dependencies": {"@openai/agents": "1"}}
            ),
            "web/agent.ts": 'import { Agent } from "@openai/agents";\n'
            'export const a = new Agent({ name: "support" });\n',
        },
    )

    result = _walk(tmp_path)

    assert _entries(result) == ["web/agent.ts"]
    assert result.agents[0].subfolder == "web"


def test_the_description_names_a_script_frameworks_key_as_the_walk_does(
    tmp_path: Path,
) -> None:
    _write(
        tmp_path,
        {
            "package.json": json.dumps(
                {"name": "bot", "dependencies": {"@anthropic-ai/claude-agent-sdk": "1"}}
            ),
            "agent.ts": 'import { query } from "@anthropic-ai/claude-agent-sdk";\n'
            "export async function run() {\n"
            '  for await (const m of query({ prompt: "hi" })) {}\n'
            "}\n",
        },
    )

    [walked] = _walk(tmp_path).agents
    described = describe_entry(tmp_path, "agent.ts", "", deadline=FOREVER)

    assert described is not None
    assert _kinds(walked) == {"ANTHROPIC_API_KEY": "required"}
    assert _kinds(described) == {"ANTHROPIC_API_KEY": "required"}


def test_a_read_in_a_script_comment_is_not_a_read() -> None:
    code = (
        "// const old = process.env.OLD_KEY;\n"
        "/* if (!process.env.GONE_KEY) {\n"
        '  throw new Error("missing");\n'
        "} */\n"
        'const url = "https://example.com";\n'
        "const live = process.env.LIVE_KEY;\n"
    )

    reads = scan_walk._script_reads(code.encode())

    assert reads == {"LIVE_KEY": ("unclear", 6)}


def test_every_script_rule_package_counts_as_an_sdk_of_its_own() -> None:
    packages = {package for _, rule, _ in scan_walk._JS_AGENT_RULES for package in rule}

    assert packages <= fd._JS_SDK_SELF_PACKAGES


def test_nested_manage_and_setup_scripts_are_never_agents(tmp_path: Path) -> None:
    _write(
        tmp_path,
        {
            "pyproject.toml": "[project]\nname = 'm'\n",
            "app/manage.py": GRAPH,
            "pkg/setup.py": GRAPH,
            "app/agent.py": GRAPH,
        },
    )

    assert _entries(_walk(tmp_path)) == ["app/agent.py"]


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        (
            (
                "def connect():\n"
                "    try:\n"
                "        host = os.environ['DB_HOST']\n"
                "        return connect_db(host)\n"
                "    except Exception:\n"
                "        return None\n"
            ),
            {"DB_HOST": "required"},
        ),
        (
            (
                "def load():\n"
                "    try:\n"
                "        val = os.environ['OPT_KEY']\n"
                "    except KeyError:\n"
                "        val = 'fallback'\n"
                "    return val\n"
            ),
            {"OPT_KEY": "optional"},
        ),
        (
            (
                "def load():\n"
                "    try:\n"
                "        val = os.environ['OPT_EXC']\n"
                "    except Exception:\n"
                "        val = 'default'\n"
                "    return val\n"
            ),
            {"OPT_EXC": "optional"},
        ),
        (
            (
                "def load():\n"
                "    try:\n"
                "        return os.environ['OPT_RET']\n"
                "    except KeyError:\n"
                "        return 'fallback'\n"
            ),
            {"OPT_RET": "optional"},
        ),
        (
            (
                "def load():\n"
                "    try:\n"
                "        return os.environ['OPT_RET_EXC']\n"
                "    except Exception:\n"
                "        return 'default'\n"
            ),
            {"OPT_RET_EXC": "optional"},
        ),
        (
            (
                "from os import environ\n"
                "from langchain_openai import ChatOpenAI\n"
                "GROQ_API_KEY = environ.get('GROQ_API_KEY')\n"
                "GROQ_BASE_URL = environ.get('GROQ_BASE_URL')\n"
                "OPENAI_BASE_URL = environ.get('OPENAI_BASE_URL')\n"
                "def build():\n"
                "    return ChatOpenAI(api_key=GROQ_API_KEY, base_url=GROQ_BASE_URL)\n"
                "def other():\n"
                "    return ChatOpenAI(api_key=GROQ_API_KEY, base_url=OPENAI_BASE_URL)\n"
            ),
            {
                "GROQ_API_KEY": "required",
                "GROQ_BASE_URL": "required",
                "OPENAI_BASE_URL": "unclear",
            },
        ),
        (
            (
                "def init_tracing():\n"
                "    return Langfuse(host=os.getenv('LANGFUSE_HOST'))\n"
                "def init_svc():\n"
                "    return Client(url=os.getenv('SERVICE_URL'))\n"
            ),
            {
                "LANGFUSE_HOST": "unclear",
                "SERVICE_URL": "unclear",
            },
        ),
        (
            (
                "from os import environ\n"
                "SHOW = environ.get('SHOW_TRACEBACKS', '').lower() in {'1', 'true'}\n"
            ),
            {"SHOW_TRACEBACKS": "optional"},
        ),
    ],
    ids=[
        "broad_try_except_exception_keeps_subscript_required",
        "keyerror_assign_fallback_is_optional",
        "exception_assign_fallback_is_optional",
        "keyerror_simple_return_fallback_is_optional",
        "exception_simple_return_fallback_is_optional",
        "module_level_environ_get_passed_into_client_kwargs",
        "non_secret_host_and_url_kwargs_stay_unclear",
        "normalized_default_compare_is_optional",
    ],
)
def test_try_environ_and_module_level_environ_get_classification(
    tmp_path: Path, code: str, expected: dict[str, str]
) -> None:
    _write(tmp_path, {"agent.py": GRAPH + "import os\n" + code})

    [agent] = _walk(tmp_path).agents

    assert _kinds(agent) == expected


def test_standalone_ts_langgraph_agent_with_dist_main_is_not_blocked_as_library(
    tmp_path: Path,
) -> None:
    _write(
        tmp_path,
        {
            "package.json": json.dumps(
                {
                    "name": "my-ts-support-agent",
                    "main": "dist/graph.js",
                    "dependencies": {"@langchain/langgraph": "^0.2.0"},
                }
            ),
            "src/graph.ts": (
                'import { StateGraph } from "@langchain/langgraph";\n'
                "export const graph = new StateGraph({}).compile();\n"
            ),
        },
    )

    result = walk_repo(tmp_path, deadline=FOREVER, strict_static=True)

    assert result.structural_negative_reason == ""
    assert result.is_library_like_manifest is False
    assert _entries(result) == ["src/graph.ts"]
    assert _agent(result, "src/graph.ts").builds == ("langgraph",)


def test_openai_agents_and_fastmcp_hybrid_is_not_blocked_as_pure_mcp_server(
    tmp_path: Path,
) -> None:
    _write(
        tmp_path,
        {
            "pyproject.toml": (
                "[project]\nname = 'hybrid'\n"
                "dependencies = ['openai-agents', 'fastmcp']\n"
            ),
            "agent.py": (
                "from agents import Agent, Runner\n"
                "from fastmcp import FastMCP\n"
                "mcp = FastMCP('tools')\n"
                "@mcp.tool()\n"
                "def ping() -> str:\n"
                "    return 'pong'\n"
                "agent = Agent(name='assistant', instructions='help users')\n"
                "def main():\n"
                "    return Runner.run_sync(agent, 'hi')\n"
            ),
        },
    )

    result = walk_repo(tmp_path, deadline=FOREVER, strict_static=True)

    assert result.structural_negative_reason == ""
    assert _entries(result) == ["agent.py"]
    assert _agent(result, "agent.py").builds == ("openai_agents",)


def test_sentry_dsn_and_observability_optional_kwargs_stay_non_required(
    tmp_path: Path,
) -> None:
    _write(
        tmp_path,
        {
            "agent.py": (
                GRAPH
                + "import os\n"
                + "import sentry_sdk\n"
                + 'sentry_sdk.init(dsn=os.getenv("SENTRY_DSN"))\n'
                + 'db_conn = connect(connection_string=os.getenv("DB_CONN"))\n'
                + 'lf = Langfuse(secret_key=os.getenv("LANGFUSE_SECRET_KEY"))\n'
                + 'hard_key = os.environ["OPENAI_API_KEY"]\n'
            ),
        },
    )

    [agent] = _walk(tmp_path).agents
    kinds = _kinds(agent)

    assert kinds["SENTRY_DSN"] == "unclear"
    assert kinds["DB_CONN"] == "unclear"
    assert kinds["LANGFUSE_SECRET_KEY"] == "unclear"
    assert kinds["OPENAI_API_KEY"] == "required"


def test_try_constructor_with_assign_none_fallback_is_optional(tmp_path: Path) -> None:
    _write(
        tmp_path,
        {
            "agent.py": (
                GRAPH
                + "import os\n"
                + "try:\n"
                + '    client = SomeClient(api_key=os.environ["OPT_CLIENT_KEY"])\n'
                + "except Exception:\n"
                + "    client = None\n"
            ),
        },
    )

    [agent] = _walk(tmp_path).agents

    assert _kinds(agent)["OPT_CLIENT_KEY"] == "optional"


@pytest.mark.parametrize(
    ("pkg", "code", "expected_builds"),
    [
        (
            "langchain",
            'import { createAgent } from "langchain";\nexport const agent = createAgent({ model: "gpt-4o" });\n',
            {"langchain"},
        ),
        (
            "@google/adk",
            'import { LlmAgent } from "@google/adk";\nexport const agent = new LlmAgent({ name: "helper" });\n',
            {"google_adk"},
        ),
        (
            "@voltagent/core",
            'import { Agent } from "@voltagent/core";\nexport const agent = new Agent({ name: "helper" });\n',
            {"voltagent", "other:voltagent"},
        ),
        (
            "@future-agi/omega-runtime",
            'import { agent } from "@future-agi/omega-runtime";\nexport const bot = agent({ tools: [] });\n',
            {"omega", "other:omega"},
        ),
    ],
    ids=["langchain", "google_adk", "voltagent_core", "omega_runtime"],
)
def test_js_agent_packages_with_dist_main_are_not_blocked_as_library(
    tmp_path: Path, pkg: str, code: str, expected_builds: set[str]
) -> None:
    _write(
        tmp_path,
        {
            "package.json": json.dumps(
                {
                    "name": "my-agent-app",
                    "main": "dist/index.js",
                    "dependencies": {pkg: "^1.0.0"},
                }
            ),
            "src/index.ts": code,
        },
    )

    result = walk_repo(tmp_path, deadline=FOREVER, strict_static=True)

    assert result.structural_negative_reason == ""
    assert result.is_library_like_manifest is False
    assert _entries(result) == ["src/index.ts"]
    assert set(_agent(result, "src/index.ts").builds) & expected_builds


def test_each_package_json_is_read_at_most_once_and_nested_sdk_self_repo_is_filtered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    polyglot = tmp_path / "polyglot"
    _write(
        polyglot,
        {
            "py_agent/pyproject.toml": "[project]\nname = 'py-agent'\n",
            "py_agent/agent.py": GRAPH,
            "vercel_app/package.json": json.dumps(
                {
                    "name": "vercel-app",
                    "main": "src/agent.ts",
                    "dependencies": {"ai": "4", "@ai-sdk/openai": "1"},
                }
            ),
            "vercel_app/src/agent.ts": (
                'import { ToolLoopAgent } from "ai";\n'
                'import { openai } from "@ai-sdk/openai";\n'
                'export const a = new ToolLoopAgent({ model: openai("gpt-4o") });\n'
            ),
            "mastra_app/package.json": json.dumps(
                {
                    "name": "mastra-app",
                    "main": "src/agent.ts",
                    "dependencies": {"@mastra/core": "0.10.0"},
                }
            ),
            "mastra_app/src/agent.ts": (
                'import { Agent } from "@mastra/core/agent";\n'
                'export const a = new Agent({ name: "bot" });\n'
            ),
            "supervisor_app/package.json": json.dumps(
                {
                    "name": "supervisor-app",
                    "main": "src/agent.ts",
                    "dependencies": {"@langchain/langgraph-supervisor": "0.0.15"},
                }
            ),
            "supervisor_app/src/agent.ts": (
                "import { createSupervisor } from '@langchain/langgraph-supervisor';\n"
                "export const sup = createSupervisor({ agents: [], llm });\n"
            ),
        },
    )

    pkg_reads: list[str] = []
    real_read = scan_walk._CappedReader.read

    def spy_read(self: scan_walk._CappedReader, path: str) -> bytes:
        if os.path.basename(path) == "package.json":
            pkg_reads.append(os.path.relpath(path, polyglot))
        return real_read(self, path)

    monkeypatch.setattr(scan_walk._CappedReader, "read", spy_read)
    result = _walk(polyglot)
    assert sorted(_entries(result)) == [
        "mastra_app/src/agent.ts",
        "py_agent/agent.py",
        "supervisor_app/src/agent.ts",
        "vercel_app/src/agent.ts",
    ]
    assert len(pkg_reads) == len(set(pkg_reads)) == 3

    sdk_repo = tmp_path / "sdk_repo"
    _write(
        sdk_repo,
        {
            "package.json": json.dumps(
                {
                    "name": "@langchain/langgraph",
                    "main": "src/graph.ts",
                }
            ),
            "src/graph.ts": (
                "import { StateGraph } from '@langchain/langgraph';\n"
                "export const g = new StateGraph<any>(s);\n"
            ),
        },
    )
    assert _entries(_walk(sdk_repo)) == []


def test_js_google_sdks_require_their_own_default_env_vars(tmp_path: Path) -> None:
    _write(
        tmp_path,
        {
            "lc_google/package.json": json.dumps(
                {
                    "name": "lc-google",
                    "main": "src/agent.ts",
                    "dependencies": {
                        "@langchain/langgraph": "0.2.0",
                        "@langchain/google-genai": "0.2.0",
                    },
                }
            ),
            "lc_google/src/agent.ts": (
                "import { StateGraph } from '@langchain/langgraph';\n"
                "import { ChatGoogleGenerativeAI } from '@langchain/google-genai';\n"
                "const llm = new ChatGoogleGenerativeAI({ model: 'gemini-2.0-flash' });\n"
                "export const g = new StateGraph<any>(s);\n"
            ),
            "vercel_google/package.json": json.dumps(
                {
                    "name": "vercel-google",
                    "main": "src/agent.ts",
                    "dependencies": {"ai": "4", "@ai-sdk/google": "1"},
                }
            ),
            "vercel_google/src/agent.ts": (
                'import { ToolLoopAgent } from "ai";\n'
                'import { google } from "@ai-sdk/google";\n'
                'export const a = new ToolLoopAgent({ model: google("gemini-2.0-flash") });\n'
            ),
            "vercel_google_factory/package.json": json.dumps(
                {
                    "name": "vercel-google-factory",
                    "main": "src/agent.ts",
                    "dependencies": {"ai": "4", "@ai-sdk/google": "1"},
                }
            ),
            "vercel_google_factory/src/agent.ts": (
                'import { ToolLoopAgent } from "ai";\n'
                'import { createGoogleGenerativeAI } from "@ai-sdk/google";\n'
                "const provider = createGoogleGenerativeAI({});\n"
                'export const a = new ToolLoopAgent({ model: provider("gemini-2.0-flash") });\n'
            ),
            "genai_google/package.json": json.dumps(
                {
                    "name": "genai-google",
                    "main": "src/agent.ts",
                    "dependencies": {
                        "@langchain/langgraph": "0.2.0",
                        "@google/genai": "1.0.0",
                    },
                }
            ),
            "genai_google/src/agent.ts": (
                "import { StateGraph } from '@langchain/langgraph';\n"
                "import { GoogleGenAI } from '@google/genai';\n"
                "const client = new GoogleGenAI({});\n"
                "export const g = new StateGraph<any>(s);\n"
            ),
        },
    )

    walked = _walk(tmp_path)
    lc = _agent(walked, "lc_google/src/agent.ts")
    vercel = _agent(walked, "vercel_google/src/agent.ts")
    vercel_factory = _agent(walked, "vercel_google_factory/src/agent.ts")
    genai = _agent(walked, "genai_google/src/agent.ts")

    assert _kinds(lc) == {"GOOGLE_API_KEY": "required"}
    assert "GEMINI_API_KEY" not in lc.env_names
    assert _kinds(vercel) == {"GOOGLE_GENERATIVE_AI_API_KEY": "required"}
    assert "GEMINI_API_KEY" not in vercel.env_names
    assert _kinds(vercel_factory) == {"GOOGLE_GENERATIVE_AI_API_KEY": "required"}
    assert "GEMINI_API_KEY" not in vercel_factory.env_names
    assert _kinds(genai) == {
        "GEMINI_API_KEY": "required",
        "GOOGLE_API_KEY": "optional",
    }


def test_weak_embedder_and_provider_helpers_are_not_offered_as_agents(tmp_path: Path) -> None:
    """Client-only helper/embedder/provider files must not be surfaced as agents when no
    recognised agent exists, while non-helper client agents are still kept."""
    helper_only = tmp_path / "helper-only"
    _write(
        helper_only,
        {
            "src/embedders/openai_embedder.py": "from openai import OpenAI\nclient = OpenAI()\n",
            "src/embedders/openrouter_embedder.py": "from openai import OpenAI\nclient = OpenAI()\n",
            "src/providers/gemini_provider.py": "from google import genai\nclient = genai.Client()\n",
            "src/app/custom_agent.py": "def run_agent(prompt):\n    return prompt\n",
        },
    )
    walk = _walk(helper_only)
    assert walk.agents == ()
    assert walk.candidate_outside_side is False

    with_real_client_agent = tmp_path / "with-agent"
    _write(
        with_real_client_agent,
        {
            "src/embedders/openai_embedder.py": "from openai import OpenAI\nclient = OpenAI()\n",
            "src/agent.py": "from openai import OpenAI\nclient = OpenAI()\n",
        },
    )
    walk_with_agent = _walk(with_real_client_agent)
    assert [agent.entry for agent in walk_with_agent.agents] == ["src/agent.py"]


def test_agent_nested_under_integrations_subfolder_is_not_dropped_as_weak_helper(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "integrations-agent"
    _write(
        repo,
        {
            "integrations/slack_bot/bot.py": "from openai import OpenAI\nclient = OpenAI()\n",
            "src/embedders/openai_embedder.py": "from openai import OpenAI\nclient = OpenAI()\n",
        },
    )
    walk = _walk(repo)
    assert [agent.entry for agent in walk.agents] == ["integrations/slack_bot/bot.py"]
    assert walk.candidate_outside_side is True
