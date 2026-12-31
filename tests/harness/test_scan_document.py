from __future__ import annotations

import json
import logging
import os
import re
import stat
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fi.alk.harness import scan_document as sd
from fi.alk.harness.agent_scan import (
    _deeper_subfolders,
    _detect_code_project,
    _enrich_rows_static,
)
from fi.alk.harness.scan_document import (
    ENV_NAMES_KEPT,
    Row,
    ScanResultInvalid,
    choose_rows,
    finish,
    root_name,
    wire_problems,
    write_agents_json,
)
from fi.alk.harness.scan_walk import Candidate

FIXTURE = Path(__file__).parent / "fixtures" / "agent_scan_e07d56fcd.json"
SHA = "0123456789abcdef0123456789abcdef01234567"
PROBLEM_NAME = re.compile(r"[a-z0-9_.\[\]]+")


@dataclass(frozen=True)
class _Candidate:
    """The walk's candidate, with the fields the document reads."""

    entry: str
    subfolder: str = ""
    sign: str = "framework"
    side: bool = False
    builds: tuple[str, ...] = ("langgraph",)
    build_may_stop: str = ""
    partial: bool = False
    env_names: tuple[str, ...] = ("OPENAI_API_KEY",)
    tools: int = 2
    prompt_files: int = 1
    evidence: tuple[tuple[str, str, int], ...] = ()
    required_env: tuple[str, ...] = ()
    unclear_env: tuple[str, ...] = ()
    env_reads: tuple[tuple[str, str, str, int], ...] = ()


def _framework(name: str = "langgraph", label: str | None = None) -> dict[str, Any]:
    return {"name": name, "version": None, "label": label}


def _row(
    entry: str,
    subfolder: str = "",
    *,
    framework: dict[str, Any] | None = None,
    finished: bool = True,
    found_by_ai: bool = False,
    **candidate: Any,
) -> Row:
    return Row(
        candidate=_Candidate(entry=entry, subfolder=subfolder, **candidate),
        framework=framework if framework is not None else _framework(),
        finished=finished,
        found_by_ai=found_by_ai,
    )


def _finish(
    rows: list[Row],
    *,
    root: str = "shop",
    commit_sha: str | None = SHA,
    truncated: bool = False,
    error: tuple[str, str] | None = None,
) -> tuple[dict[str, Any], bytes, bool]:
    body, dropped = finish(
        rows=rows,
        root_name=root,
        commit_sha=commit_sha,
        truncated=truncated,
        error=error,
    )
    document = json.loads(body)
    assert wire_problems(document) == []
    return document, body, dropped


def _confidence(*rows: Row) -> list[str]:
    document, _, _ = _finish(list(rows))
    return [agent["confidence"] for agent in document["agents"]]


def test_found_lists_each_agent_in_the_platform_format() -> None:
    graph = _row(
        "services/support/graph.py",
        "services/support",
        env_names=("OPENAI_API_KEY", "SUPPORT_DB_URL"),
        tools=3,
        evidence=(("builds langgraph", "services/support/graph.py", 12),),
    )
    root = _row(
        "main.py",
        framework=_framework("other", "llama_index"),
        builds=("llama_index",),
        tools=0,
        prompt_files=0,
    )

    document, _, dropped = _finish([root, graph])

    assert dropped is False
    assert list(document) == [
        "schema_version",
        "status",
        "commit_sha",
        "agents",
        "truncated",
        "error",
    ]
    assert document == {
        "schema_version": "futureagi.agent-scan.v1",
        "status": "found",
        "commit_sha": SHA,
        "agents": [
            {
                "name": "support",
                "subfolder": "services/support",
                "entry": "services/support/graph.py",
                "framework": {"name": "langgraph", "version": None, "label": None},
                "confidence": "high",
                "evidence": [
                    "Builds with LangGraph in services/support/graph.py, line 12."
                ],
                "env_names": ["OPENAI_API_KEY", "SUPPORT_DB_URL"],
                "required_env_names": [],
                "estimates": {"tools": 3, "prompt_files": 1},
                "entry_options": [
                    {"path": "services/support/graph.py", "reason": "picked"}
                ],
            },
            {
                "name": "shop",
                "subfolder": "",
                "entry": "main.py",
                "framework": {"name": "other", "version": None, "label": "llama_index"},
                "confidence": "medium",
                "evidence": [],
                "env_names": ["OPENAI_API_KEY"],
                "required_env_names": [],
                "estimates": {"tools": 0, "prompt_files": 0},
                "entry_options": [{"path": "main.py", "reason": "picked"}],
            },
        ],
        "truncated": False,
        "error": None,
    }
    expected_keys = [
        "name",
        "subfolder",
        "entry",
        "framework",
        "confidence",
        "evidence",
        "env_names",
        "required_env_names",
        "estimates",
        "entry_options",
    ]
    assert [list(agent) for agent in document["agents"]] == [expected_keys] * 2
    assert sd._AGENT_KEYS == (
        "name",
        "subfolder",
        "entry",
        "framework",
        "confidence",
        "evidence",
        "env_names",
        "estimates",
    )
    assert sd._OPTIONAL_AGENT_KEYS == (
        "required_env_names",
        "required_env_choices",
        "entry_options",
        "instrumentation",
        "code_project",
        "tools",
        "tool_names",
        "prompt",
        "run_mode",
        "install_command",
        "start_command",
        "framework_version",
        "secondary_frameworks",
        "env_names_truncated",
    )

    none, _, _ = _finish([])
    assert (none["status"], none["agents"], none["error"]) == ("none", [], None)
    error, _, _ = _finish([], error=("scan_timed_out", "The scan ran out of time."))
    assert error["status"] == "error"
    assert error["error"] == {
        "code": "scan_timed_out",
        "message": "The scan ran out of time.",
    }
    assert error["truncated"] is False


def test_confidence_rules() -> None:
    assert _confidence(_row("a.py", "a")) == ["high"]
    assert _confidence(_row("a.py", "a", builds=("langchain",))) == ["medium"]
    assert _confidence(_row("a.py", "a", framework=_framework("other", "dspy"))) == [
        "medium"
    ]
    assert _confidence(_row("a.py", "a", framework=_framework("unknown"))) == ["low"]
    assert _confidence(_row("a.py", "a", framework=_framework("none"), builds=())) == [
        "low"
    ]
    assert _confidence(_row("a.py", "a", found_by_ai=True)) == ["low"]
    assert _confidence(_row("a.py", "a", build_may_stop="graphs")) == ["low"]
    assert _confidence(_row("a.py", "a", build_may_stop="agent_py")) == ["low"]
    assert _confidence(_row("a.py", "a", partial=True)) == ["low"]
    assert _confidence(_row("a.py", "a", finished=False)) == ["low"]
    # Two agents in one folder both build cleanly, but a build of that folder can't pick one.
    assert _confidence(_row("a/one.py", "a"), _row("a/two.py", "a")) == ["low", "low"]
    assert _confidence(_row("a/one.py", "a"), _row("b/two.py", "b")) == ["high", "high"]

    document, _, _ = _finish(
        [
            _row("tests/t.py", "tests", side=True),
            _row("c/low.py", "c", framework=_framework("unknown")),
            _row("b/medium.py", "b", builds=()),
            _row("z/high.py", "z"),
            _row("a/high.py", "a"),
        ]
    )
    assert [agent["entry"] for agent in document["agents"]] == [
        "a/high.py",
        "z/high.py",
        "b/medium.py",
        "c/low.py",
        "tests/t.py",
    ]


def test_sharing_a_folder_is_decided_over_the_rows_written() -> None:
    shares = sd._TEMPLATES["shares_folder"]

    # The neighbour breaks the platform's path rule, so it isn't written and nothing is shared.
    document, _, dropped = _finish(
        [_row("svc/main.py", "svc"), _row("svc/../x.py", "svc")]
    )
    assert dropped is True
    assert [agent["entry"] for agent in document["agents"]] == ["svc/main.py"]
    assert document["agents"][0]["confidence"] == "high"
    assert shares not in document["agents"][0]["evidence"]

    # The neighbour is the fifty-first, cut by the cap.
    rows = [_row(f"f{i:02}/main.py", f"f{i:02}") for i in range(50)]
    rows.append(_row("f00/tests/test_main.py", "f00", side=True))
    document, _, dropped = _finish(rows)
    assert dropped is True
    assert len(document["agents"]) == 50
    assert {agent["confidence"] for agent in document["agents"]} == {"high"}

    # The neighbour repeats an entry already listed.
    document, _, _ = _finish(
        [_row("svc/main.py", "svc"), _row("svc/main.py", "svc", found_by_ai=True)]
    )
    assert [(agent["entry"], agent["confidence"]) for agent in document["agents"]] == [
        ("svc/main.py", "high")
    ]

    document, _, _ = _finish([_row("svc/main.py", "svc"), _row("svc/other.py", "svc")])
    assert all(shares in agent["evidence"] for agent in document["agents"])


def test_an_uppercase_commit_is_lowercased() -> None:
    assert _finish([_row("a.py")], commit_sha=SHA.upper())[0]["commit_sha"] == SHA
    assert (
        _finish([_row("a.py")], commit_sha="0123456789ABCdef" * 2 + "01234567")[0][
            "commit_sha"
        ]
        == SHA
    )
    assert _finish([_row("a.py")], commit_sha=None)[0]["commit_sha"] is None
    assert _finish([_row("a.py")], commit_sha=SHA[:39])[0]["commit_sha"] is None
    assert _finish([_row("a.py")], commit_sha="g" * 40)[0]["commit_sha"] is None
    assert _finish([_row("a.py")], commit_sha=SHA + "\n")[0]["commit_sha"] is None


def test_rows_and_an_error_together_keep_the_rows() -> None:
    error = ("scan_timed_out", "The scan ran out of time.")

    document, _, dropped = _finish([_row("a/main.py", "a")], error=error)
    assert document["status"] == "found"
    assert document["error"] is None
    assert document["truncated"] is True
    assert [agent["entry"] for agent in document["agents"]] == ["a/main.py"]
    assert dropped is False

    # Every row given breaks a rule: nothing is left to list, and the error was already dropped.
    document, _, dropped = _finish([_row("a/../main.py", "a")], error=error)
    assert (document["status"], document["agents"], document["error"]) == (
        "none",
        [],
        None,
    )
    assert document["truncated"] is True
    assert dropped is True


def test_names_evidence_and_paths_always_fit_the_platform_rules() -> None:
    def job(agent_name: Any = None, repository: Any = None) -> Any:
        metadata = {} if agent_name is None else {"agent_name": agent_name}
        return SimpleNamespace(
            metadata=metadata, source=SimpleNamespace(repository=repository)
        )

    assert root_name(job(" Support\u2003Bot\x00 ", "org/shop.git")) == "Support Bot"
    assert root_name(job(3, "org/shop.git")) == "shop"
    assert root_name(job("\u200b\u3000", "https://github.com/org/shop.git/")) == "shop"
    assert root_name(job(None, "shop")) == "shop"
    assert root_name(job(None, ".git")) == "agent"
    assert root_name(job()) == "agent"

    document, _, _ = _finish(
        [
            _row("a/svc/main.py", "a/svc"),
            _row("b/svc/app.py", "b/svc"),
            _row("c/api/main.py", "c/api"),
            _row("d/api/main.py", "d/api"),
            _row("main.py"),
            _row("server.py"),
        ],
        root="shop",
    )
    assert sorted(agent["name"] for agent in document["agents"]) == [
        "api (c/api/main.py)",
        "api (d/api/main.py)",
        "shop (main.py)",
        "shop (server.py)",
        "svc (app.py)",
        "svc (main.py)",
    ]
    assert (
        _finish([_row("main.py")], root="x" * 300)[0]["agents"][0]["name"] == "x" * 255
    )
    assert (
        _finish([_row("main.py")], root="\u200b\x00")[0]["agents"][0]["name"] == "agent"
    )

    long_path = "deep/" * 90 + "graph.py"
    facts = tuple(("builds langgraph", f"f{i}/graph.py", i + 1) for i in range(7))
    row = _row(
        long_path,
        "deep",
        evidence=(("builds langgraph", long_path, 4), *facts),
        env_names=tuple(f"NAME_{i}" for i in range(60)),
        build_may_stop="graphs",
        partial=True,
        finished=False,
    )
    agent = _finish([row])[0]["agents"][0]
    assert len(agent["evidence"]) == 5
    assert all(0 < len(sentence) <= 200 for sentence in agent["evidence"])
    assert agent["evidence"][0].startswith("Builds with LangGraph in …/")
    assert agent["evidence"][0].endswith("deep/graph.py, line 4.")
    assert agent["evidence"][1:4] == [
        sd._TEMPLATES["graphs_may_stop"],
        sd._TEMPLATES["not_finished"],
        sd._TEMPLATES["partial"],
    ]
    assert agent["env_names"] == [f"NAME_{i}" for i in range(50)]

    assert sd._LONGEST_TEMPLATE == max(
        len(template) for template in sd._TEMPLATES.values()
    )
    assert sd._LONGEST_TEMPLATE + sd._PATH_ROOM <= sd.EVIDENCE_MAX
    assert sd._PATH_ROOM == 120

    aside = (("openai_agents_set_aside", "", 0),)
    assert (
        sd._TEMPLATES["openai_agents_set_aside"]
        in _finish(
            [_row("a/main.py", "a", framework=_framework("unknown"), evidence=aside)]
        )[0]["agents"][0]["evidence"]
    )
    assert (
        _finish(
            [
                _row(
                    "a/main.py",
                    "a",
                    framework=_framework("openai_agents"),
                    evidence=aside,
                )
            ]
        )[0]["agents"][0]["evidence"]
        == []
    )


def test_clean_name_collapses_every_kind_of_space() -> None:
    assert sd._clean_name("a\u2003\u3000b") == "a b"
    assert sd._clean_name("\u3000a \t\n b\u2028c\u00a0d\u205f ") == "a b c d"
    assert (
        sd._clean_name("a\u200bb\x00c\x1bd\ue000e\ud800f\u202eg\ufeffh") == "abcdefgh"
    )
    assert sd._clean_name("\u3000\u2003\u200b") == ""
    assert _finish([_row("main.py")], root="Shop\u3000\u2003Bot")[0]["agents"][0][
        "name"
    ] == ("Shop Bot")


def test_a_sentence_never_names_a_path_the_path_rule_refuses() -> None:
    undecodable = os.fsdecode(b"agent\xff.py")
    refused = [
        undecodable,
        "../agent.py",
        "/srv/agent.py",
        "my agent.py",
        "a//agent.py",
        "agent.py\n",
        "x" * 513,
        "",
        None,
    ]
    for kind in ("builds langgraph", "graph", "agent_py", "client openai", "project"):
        for path in refused:
            sentence = sd._sentence(kind, path, 3)
            assert sentence is not None
            assert sd._UNNAMED_PATH in sentence
            if path:
                assert path not in sentence
            assert "\udcff" not in sentence
            sentence.encode("utf-8")
            assert len(sentence) <= 200

    long_path = "d/" * 200 + "agent.py"
    sentence = sd._sentence("builds langgraph", long_path, 3)
    assert "…/" in sentence and sentence.endswith("/d/agent.py, line 3.")
    assert len(sentence) <= 200

    one_long_part = "a" * 300 + ".py"
    sentence = sd._sentence("agent_py", one_long_part, 0)
    assert "…" in sentence and len(sentence) <= 200

    assert sd._sentence("client open ai!", "app.py", 1) == (
        "Creates a client for a model provider in app.py, line 1."
    )
    assert sd._sentence("client openai", "app.py", 1) == (
        "Creates a client for openai in app.py, line 1."
    )
    assert sd._sentence("builds \x00", "app.py", 1) == (
        "Builds with an agent framework in app.py, line 1."
    )
    assert sd._sentence("no_such_fact", "app.py", 1) is None


def test_the_file_is_compact_utf8_and_never_fails_on_broken_characters() -> None:
    undecodable = os.fsdecode(b"agent\xff.py")
    rows = [
        _row("main.py", evidence=(("builds langgraph", undecodable, 2),)),
        _row("x" + undecodable, "x" + undecodable),
    ]

    document, body, dropped = _finish(rows, root="Café\ud800 Bot")

    assert body == json.dumps(
        document, ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")
    body.decode("utf-8")
    assert "Café Bot".encode("utf-8") in body
    assert b"\\u00e9" not in body
    assert b"\n" not in body
    assert dropped is True
    assert [agent["entry"] for agent in document["agents"]] == ["main.py"]
    assert document["agents"][0]["evidence"] == [
        "Builds with LangGraph in a file in this folder, line 2."
    ]


def test_finish_never_writes_more_than_fifty() -> None:
    rows = [_row(f"f{i:02}/main.py", f"f{i:02}") for i in range(60)]

    document, _, dropped = _finish(rows)

    assert len(document["agents"]) == 50
    assert document["truncated"] is True
    assert dropped is True
    assert [agent["entry"] for agent in document["agents"]] == [
        f"f{i:02}/main.py" for i in range(50)
    ]

    fifty, _, dropped = _finish(rows[:50])
    assert (len(fifty["agents"]), fifty["truncated"], dropped) == (50, False, False)

    first = _row("a/main.py", "a")
    again = _row("a/main.py", "b", found_by_ai=True)
    chosen, left_out = choose_rows([_row("z/main.py", "z"), first, again], limit=50)
    assert [row.candidate.entry for row in chosen] == ["a/main.py", "z/main.py"]
    assert chosen[0] is first
    assert left_out is True
    chosen, left_out = choose_rows(rows, limit=3)
    assert (len(chosen), left_out) == (3, True)
    assert choose_rows(rows[:3]) == (
        sorted(rows[:3], key=lambda row: row.candidate.entry),
        False,
    )


def test_the_models_rows_are_chosen_first_only_when_asked() -> None:
    graph = _row("a/graph.py", "a")
    helpers = [
        _row(f"{name}/main.py", name, sign="client", builds=()) for name in ("b", "c")
    ]
    found = _row("z/agent.ts", "z", found_by_ai=True, builds=())
    in_tests = _row("tests/agent.ts", "tests", side=True, found_by_ai=True, builds=())
    rows = [graph, *helpers, found, in_tests]

    def entries(chosen: list[Row]) -> list[str]:
        return [row.candidate.entry for row in chosen]

    plain, plain_left_out = choose_rows(rows, limit=3)
    first, first_left_out = choose_rows(rows, limit=3, models_first=True)
    many = [
        _row(f"h{i:02}/main.py", f"h{i:02}", sign="client", builds=())
        for i in range(49)
    ]
    body, dropped = finish(
        rows=[graph, *many, found],
        root_name="shop",
        commit_sha=SHA,
        truncated=False,
        error=None,
        models_first=True,
    )
    written = [agent["entry"] for agent in json.loads(body)["agents"]]

    assert _confidence(graph, *helpers, found) == ["high", "medium", "medium", "low"]
    assert (entries(plain), plain_left_out) == (
        ["a/graph.py", "b/main.py", "c/main.py"],
        True,
    )
    assert (entries(first), first_left_out) == (
        ["a/graph.py", "z/agent.ts", "b/main.py"],
        True,
    )
    # Which rows are kept changes; the order they are written in does not.
    assert dropped is True
    assert written == [
        "a/graph.py",
        *(f"h{i:02}/main.py" for i in range(48)),
        "z/agent.ts",
    ]


def test_a_row_the_platform_rules_reject_is_dropped_with_truncated(
    caplog: pytest.LogCaptureFixture,
) -> None:
    good = _row("good/main.py", "good")
    bad = [
        _row("bad/../escape.py", "bad"),
        _row(
            "label/main.py", "label", framework={"name": "langgraph", "version": None}
        ),
        _row("env/main.py", "env", env_names=("BAD-NAME-sk-fake-123",)),
        _row("tools/main.py", "tools", tools=-1),
        _row("word/main.py", "word", framework=_framework("autogen")),
    ]

    with caplog.at_level(logging.WARNING, logger="fi.alk.harness.scan_document"):
        document, _, dropped = _finish([good, *bad])

    assert [agent["entry"] for agent in document["agents"]] == ["good/main.py"]
    assert document["status"] == "found"
    assert document["truncated"] is True
    assert dropped is True
    left_out = [record.getMessage() for record in caplog.records]
    assert len(left_out) == len(bad)
    assert all(
        message.startswith("agent scan: row left out, problem=") for message in left_out
    )
    assert "sk-fake-123" not in caplog.text
    assert "escape" not in caplog.text

    document, _, dropped = _finish(bad)
    assert (document["status"], document["agents"], document["truncated"]) == (
        "none",
        [],
        True,
    )
    assert dropped is True


def test_a_bad_top_level_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    def problem(**changes: Any) -> str:
        arguments: dict[str, Any] = {
            "rows": [],
            "root_name": "shop",
            "commit_sha": SHA,
            "truncated": False,
            "error": None,
        }
        arguments.update(changes)
        with pytest.raises(ScanResultInvalid) as raised:
            finish(**arguments)
        assert raised.value.problem in str(raised.value)
        return raised.value.problem

    assert problem(error=("Scan-Failed", "The scan failed.")) == "error.code.pattern"
    assert problem(error=("scan_failed", "  ")) == "error.message.blank"
    assert problem(error=("scan_failed", "m" * 2001)) == "error.message.too_long"
    assert (
        problem(error=("scan_failed", "sk-fake-123\x00")) == "error.message.null_byte"
    )
    assert "sk-fake-123" not in problem(error=("sk-fake-123", "The scan failed."))

    monkeypatch.setattr(sd, "MAX_BYTES", 100)
    assert problem(rows=[_row("main.py")]) == "document.too_large"

    assert wire_problems([]) == ["not_an_object"]
    assert wire_problems({"schema_version": "futureagi.agent-scan.v1"}) == [
        "status.missing",
        "commit_sha.missing",
        "agents.missing",
        "truncated.missing",
        "error.missing",
    ]


def test_the_file_matches_the_platform_serializer() -> None:
    fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
    assert fixture["serializer_commit"] == "e07d56fcd"
    cases = fixture["cases"]
    assert len(cases) > 100
    assert {case["accepted"] for case in cases} == {True, False}
    # Lone surrogates and null bytes reach the reader only as escapes in the text.
    assert any("\\ud800" in case["document_text"] for case in cases)
    assert any("\\u0000" in case["document_text"] for case in cases)

    disagreements = []
    for case in cases:
        problems = wire_problems(json.loads(case["document_text"]))
        if (problems == []) != case["accepted"]:
            disagreements.append((case["name"], case["accepted"], problems))
        assert all(PROBLEM_NAME.fullmatch(problem) for problem in problems), case[
            "name"
        ]
    assert disagreements == []


def test_a_failed_write_leaves_no_agents_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, body, _ = _finish([_row("main.py")])

    written = write_agents_json(tmp_path / "ok", body)
    assert written == tmp_path / "ok" / "agents.json"
    assert written.read_bytes() == body
    assert stat.S_IMODE(written.stat().st_mode) == 0o644
    assert [path.name for path in (tmp_path / "ok").iterdir()] == ["agents.json"]

    def refuse(*args: Any, **kwargs: Any) -> None:
        raise OSError("disk full")

    for name in ("replace", "fsync"):
        output = tmp_path / name
        output.mkdir()
        with monkeypatch.context() as patch:
            patch.setattr(sd.os, name, refuse)
            with pytest.raises(OSError):
                write_agents_json(output, body)
        assert list(output.iterdir()) == []

    earlier = tmp_path / "earlier"
    earlier.mkdir()
    (earlier / "agents.json").write_bytes(b"{}")
    with monkeypatch.context() as patch:
        patch.setattr(sd.os, "replace", refuse)
        with pytest.raises(OSError):
            write_agents_json(earlier, body)
    assert [path.name for path in earlier.iterdir()] == ["agents.json"]
    assert (earlier / "agents.json").read_bytes() == b"{}"


def test_a_disambiguating_suffix_survives_the_255_cut() -> None:
    document, _, _ = _finish([_row("a/main.py"), _row("b/main.py")], root="x" * 300)

    names = sorted(agent["name"] for agent in document["agents"])
    assert names == [
        "x" * (255 - len(" (a/main.py)")) + " (a/main.py)",
        "x" * (255 - len(" (b/main.py)")) + " (b/main.py)",
    ]


def test_a_chat_model_row_is_low_with_its_own_sentence() -> None:
    evidence = (("model langchain", "app/bot.py", 4),)

    agent = _finish(
        [
            _row(
                "app/bot.py",
                "app",
                sign="model",
                builds=(),
                evidence=evidence,
                framework=_framework("langchain"),
            )
        ]
    )[0]["agents"][0]

    assert agent["confidence"] == "low"
    assert agent["evidence"] == [
        "Calls a chat model through LangChain in app/bot.py, line 4."
    ]
    assert sd._sentence("model no such!", "app.py", 1) == (
        "Calls a chat model through an agent framework in app.py, line 1."
    )


def test_env_names_past_the_cap_keep_the_names_the_code_reads_first() -> None:
    code = tuple(f"CODE_{number:02d}" for number in range(ENV_NAMES_KEPT))
    row = replace(
        _row("main.py", env_names=code, unclear_env=code),
        required_env_names=("CODE_03", "EXTRA_A", "EXTRA_B"),
    )

    document, _, _ = _finish([row])

    agent = document["agents"][0]
    assert agent["env_names"] == list(code)
    assert agent["required_env_names"] == ["CODE_03"]


def test_the_models_required_picks_are_kept_only_when_the_code_reads_them() -> None:
    row = replace(
        _row(
            "main.py",
            env_names=("LOG_LEVEL", "OPENAI_API_KEY"),
            unclear_env=("OPENAI_API_KEY",),
        ),
        required_env_names=("EXTRA_A", "LOG_LEVEL", "OPENAI_API_KEY"),
    )

    document, _, _ = _finish([row])

    agent = document["agents"][0]
    assert agent["env_names"] == ["LOG_LEVEL", "OPENAI_API_KEY"]
    assert agent["required_env_names"] == ["OPENAI_API_KEY"]


def test_required_env_names_outside_env_names_are_refused() -> None:
    document, _, _ = _finish([_row("main.py")])
    document["agents"][0].update(env_names=["A_KEY"], required_env_names=["OTHER_KEY"])

    assert wire_problems(document) == ["agents[0].required_env_names.not_in_env_names"]


def test_past_the_name_cap_required_then_unclear_then_read_names_are_kept() -> None:
    optional = tuple(f"APP_OPT_{number:02d}" for number in range(ENV_NAMES_KEPT))
    required = _row(
        "main.py",
        env_names=(*optional, "STRIPE_API_KEY"),
        required_env=("STRIPE_API_KEY",),
        env_reads=tuple((name, "optional", "config.py", 1) for name in optional),
    )
    templates = tuple(f"T{number:02d}" for number in range(ENV_NAMES_KEPT - 1))
    ranked = _row(
        "graph.py",
        env_names=(*templates, "CODE_OPT", "MAYBE"),
        unclear_env=("MAYBE",),
        env_reads=(
            *((name, "optional", ".env.example", 0) for name in templates),
            ("CODE_OPT", "optional", "graph.py", 3),
            ("MAYBE", "unclear", "graph.py", 4),
        ),
    )

    kept = sd._wire_row(required, name="shop", shares=False)
    order = sd._wire_row(ranked, name="shop", shares=False)

    assert len(kept["env_names"]) == ENV_NAMES_KEPT
    assert kept["required_env_names"] == ["STRIPE_API_KEY"]
    assert "STRIPE_API_KEY" in kept["env_names"]
    assert "APP_OPT_49" not in kept["env_names"]
    assert order["env_names"] == [*templates[:-1], "CODE_OPT", "MAYBE"]


def test_a_lone_model_key_the_code_reads_is_required() -> None:
    row = _row(
        "agent/graph.py",
        env_names=("ANALYST_MODEL", "ANTHROPIC_API_KEY", "ROW_LIMIT"),
        env_reads=(
            ("ANALYST_MODEL", "optional", "agent/config.py", 40),
            ("ANTHROPIC_API_KEY", "optional", "agent/config.py", 39),
            ("ROW_LIMIT", "optional", "agent/config.py", 41),
        ),
    )

    agent = sd._wire_row(row, name="analyst", shares=False)

    assert agent["required_env_names"] == ["ANTHROPIC_API_KEY"]
    assert "required_env_choices" not in agent
    assert wire_problems(_finish([row])[0]) == []


def test_several_model_keys_the_code_reads_become_one_choice() -> None:
    row = _row(
        "support_desk/run.py",
        env_names=("AGENTCC_API_KEY", "AGENTCC_MODEL", "MODEL", "OPENAI_API_KEY"),
        env_reads=(
            ("AGENTCC_API_KEY", "optional", "support_desk/run.py", 60),
            ("AGENTCC_MODEL", "optional", "support_desk/run.py", 59),
            ("MODEL", "optional", "support_desk/run.py", 66),
            ("OPENAI_API_KEY", "unclear", "support_desk/run.py", 72),
        ),
        unclear_env=("OPENAI_API_KEY",),
    )

    document, _, _ = _finish([row])

    agent = document["agents"][0]
    assert agent["required_env_names"] == []
    assert agent["required_env_choices"] == [["AGENTCC_API_KEY", "OPENAI_API_KEY"]]
    assert wire_problems(document) == []


def test_a_model_key_the_code_requires_leaves_the_others_optional() -> None:
    row = _row(
        "main.py",
        env_names=("ANTHROPIC_API_KEY", "OPENAI_API_KEY"),
        required_env=("OPENAI_API_KEY",),
        env_reads=(
            ("ANTHROPIC_API_KEY", "optional", "main.py", 3),
            ("OPENAI_API_KEY", "required", "main.py", 2),
        ),
    )

    agent = sd._wire_row(row, name="shop", shares=False)

    assert agent["required_env_names"] == ["OPENAI_API_KEY"]
    assert "required_env_choices" not in agent


def test_a_model_key_only_a_template_lists_is_not_required() -> None:
    row = _row(
        "main.py",
        env_names=("OPENAI_API_KEY",),
        env_reads=(("OPENAI_API_KEY", "optional", ".env.example", 0),),
    )

    agent = sd._wire_row(row, name="shop", shares=False)

    assert agent["required_env_names"] == []
    assert "required_env_choices" not in agent


def test_google_keys_are_left_out_when_the_agent_can_use_vertex() -> None:
    row = _row(
        "main.py",
        env_names=("GEMINI_API_KEY", "GOOGLE_GENAI_USE_VERTEXAI", "OPENAI_API_KEY"),
        env_reads=(
            ("GEMINI_API_KEY", "optional", "main.py", 4),
            ("GOOGLE_GENAI_USE_VERTEXAI", "optional", "main.py", 3),
            ("OPENAI_API_KEY", "optional", "main.py", 5),
        ),
    )

    agent = sd._wire_row(row, name="shop", shares=False)

    assert agent["required_env_names"] == ["OPENAI_API_KEY"]
    assert "required_env_choices" not in agent


@pytest.mark.parametrize(
    ("choices", "problem"),
    [
        ("A_KEY", "agents[0].required_env_choices.not_a_list"),
        ([["A_KEY"]], "agents[0].required_env_choices[0].too_few"),
        (
            [["A_KEY", "OTHER_KEY"]],
            "agents[0].required_env_choices[0].not_in_env_names",
        ),
        ([["A_KEY", "B_KEY"]], "agents[0].required_env_choices[0].also_required"),
        ([["A_KEY", "B_KEY"]] * 9, "agents[0].required_env_choices.too_many"),
    ],
)
def test_bad_required_env_choices_are_refused(choices: Any, problem: str) -> None:
    document, _, _ = _finish([_row("main.py")])
    required = ["B_KEY"] if problem.endswith("also_required") else []
    document["agents"][0].update(
        env_names=["A_KEY", "B_KEY"],
        required_env_names=required,
        required_env_choices=choices,
    )

    assert problem in wire_problems(document)


@pytest.mark.parametrize(
    ("instrumentation", "expected_present"),
    [("traceai", True), ("opentelemetry", True), ("none", False)],
)
def test_instrumentation_wire_field_emitted_only_when_detected(
    instrumentation: str, expected_present: bool
) -> None:
    row = Row(
        _row("src/main.ts").candidate,
        _framework("langgraph"),
        True,
        False,
        instrumentation=instrumentation,
    )
    document, _, _ = _finish([row])
    agent = document["agents"][0]
    assert wire_problems(document) == []
    if expected_present:
        assert agent["instrumentation"] == instrumentation
    else:
        assert "instrumentation" not in agent


@pytest.mark.parametrize(
    ("bad_value", "expected_problem"),
    [
        ("datadog", "agents[0].instrumentation.choice"),
        ("other", "agents[0].instrumentation.choice"),
        (123, "agents[0].instrumentation.choice"),
        (None, "agents[0].instrumentation.null"),
    ],
)
def test_bad_instrumentation_value_is_refused(
    bad_value: Any, expected_problem: str
) -> None:
    document, _, _ = _finish([_row("src/main.ts")])
    document["agents"][0]["instrumentation"] = bad_value
    assert expected_problem in wire_problems(document)


def test_entry_options_list_the_entry_first_with_each_reason() -> None:
    row = replace(
        _row("src/server.ts"),
        entry_options=(
            ("src/main.ts", "picked"),
            ("src/server.ts", "start_command"),
            ("src/routes.ts", "serves"),
            ("src/../escape.ts", "runnable"),
            ("src/odd.ts", "guessed"),
            *((f"src/tool_{index}.ts", "runnable") for index in range(12)),
        ),
    )

    document, _, _ = _finish([row])

    options = document["agents"][0]["entry_options"]
    assert options[:3] == [
        {"path": "src/server.ts", "reason": "start_command"},
        {"path": "src/main.ts", "reason": "picked"},
        {"path": "src/routes.ts", "reason": "serves"},
    ]
    assert len(options) == 10
    assert options[3:] == [
        {"path": f"src/tool_{index}.ts", "reason": "runnable"} for index in range(7)
    ]


def test_a_row_without_options_lists_its_entry_as_picked() -> None:
    document, _, _ = _finish([_row("agent.py", "agent")])

    assert document["agents"][0]["entry_options"] == [
        {"path": "agent.py", "reason": "picked"}
    ]


@pytest.mark.parametrize(
    ("options", "problem"),
    [
        ("main.py", "agents[0].entry_options.not_a_list"),
        ([], "agents[0].entry_options.empty"),
        (
            [{"path": "main.py", "reason": "picked"}] * 11,
            "agents[0].entry_options.too_many",
        ),
        ([{"path": "main.py"}], "agents[0].entry_options[0].reason.missing"),
        (
            [{"path": "main.py", "reason": "picked", "line": 1}],
            "agents[0].entry_options[0].unknown_keys",
        ),
        (
            [{"path": "/main.py", "reason": "picked"}],
            "agents[0].entry_options[0].path.pattern",
        ),
        (
            [{"path": "main.py", "reason": "liked"}],
            "agents[0].entry_options[0].reason.choice",
        ),
        (
            [{"path": "app.py", "reason": "picked"}],
            "agents[0].entry_options[0].not_the_entry",
        ),
    ],
)
def test_bad_entry_options_are_refused(options: Any, problem: str) -> None:
    document, _, _ = _finish([_row("main.py")])
    document["agents"][0]["entry_options"] = options

    assert problem in wire_problems(document)


def test_row_required_env_choices_and_optional_wire_fields() -> None:
    row = replace(
        _row(
            "agent.py",
            env_names=("DB_URL",),
            required_env=("DB_URL",),
            env_reads=(("DB_URL", "required", "agent.py", 4),),
            tools=2,
        ),
        required_env_choices=(
            ("ANTHROPIC_API_KEY", "OPENAI_API_KEY"),
            ("DB_URL", "FALLBACK_DB_URL"),
        ),
        tools=(
            {
                "name": "lookup_order",
                "file": "tools.py",
                "line": 3,
                "kind": "python_decorator:tool",
            },
            {
                "name": "transfer_to_billing",
                "file": "agent.py",
                "line": 12,
                "kind": "python_handoff_tool",
            },
        ),
        tool_names=("lookup_order", "transfer_to_billing"),
        prompt={
            "has_prompt": True,
            "prompt_text": "You are a support assistant.",
            "prompt_files": ["agent.py"],
            "prompt_source": "python_kwarg:prompt",
            "confidence": "high",
        },
        run_mode={
            "mode": "cli",
            "language": "python",
            "runtime_version": "3.12",
            "port": None,
            "install_family": "pip",
            "runtime_supported": True,
            "confidence": "high",
        },
        install_command="pip install -r requirements.txt",
        start_command="python agent.py",
        framework_version="0.2.55",
        secondary_frameworks=("langchain",),
    )

    document, _, dropped = _finish([row])

    assert dropped is False
    agent = document["agents"][0]
    assert agent["required_env_names"] == ["DB_URL"]
    assert agent["required_env_choices"] == [["ANTHROPIC_API_KEY", "OPENAI_API_KEY"]]
    assert {"DB_URL", "ANTHROPIC_API_KEY", "OPENAI_API_KEY"} <= set(agent["env_names"])
    assert agent["estimates"]["tools"] == 2
    assert agent["tool_names"] == ["lookup_order", "transfer_to_billing"]
    assert len(agent["tools"]) == 2
    assert agent["prompt"]["has_prompt"] is True
    assert agent["run_mode"]["mode"] == "cli"
    assert agent["install_command"] == "pip install -r requirements.txt"
    assert agent["start_command"] == "python agent.py"
    assert agent["framework_version"] == "0.2.55"
    assert agent["secondary_frameworks"] == ["langchain"]


def test_finish_sheds_optional_enrichment_for_50_large_rows_under_max_bytes() -> None:
    heavy_tools = tuple(
        {
            "name": f"tool_{idx}",
            "file": "tools.py",
            "line": idx + 1,
            "kind": "python_decorator:tool",
            "description": "d" * 200,
        }
        for idx in range(100)
    )
    heavy_prompt = {
        "has_prompt": True,
        "prompt_text": "You are a helpful agent. " * 80,
        "prompt_files": ["prompts/system.md"],
        "prompt_source": "prompt_asset_file",
        "confidence": "high",
    }
    rows = [
        replace(
            _row(
                f"agent_{i:02d}/main.py",
                f"agent_{i:02d}",
                env_names=("OPENAI_API_KEY",),
                required_env=("OPENAI_API_KEY",),
                tools=100,
            ),
            tools=heavy_tools,
            tool_names=tuple(f"tool_{idx}" for idx in range(100)),
            prompt=heavy_prompt,
            run_mode={"mode": "cli", "language": "python", "confidence": "high"},
            install_command="pip install -r requirements.txt",
            start_command="python main.py",
            tools_counted=True,
        )
        for i in range(50)
    ]

    document, body, dropped = _finish(rows)

    assert dropped is False
    assert len(body) <= sd.MAX_BYTES
    assert len(document["agents"]) == 50
    assert all(a["estimates"]["tools"] == 100 for a in document["agents"])
    assert all(a["estimates"]["tools_counted"] is True for a in document["agents"])
    assert all("tools" not in a for a in document["agents"])


def test_estimates_tools_counted_and_tools_validation_in_wire_problems() -> None:
    row = replace(_row("main.py", tools=0), tools_counted=False)
    document, _, _ = _finish([row])
    agent = document["agents"][0]
    assert agent["estimates"] == {
        "tools": 0,
        "prompt_files": 1,
        "tools_counted": False,
    }
    assert "tools" not in agent

    bad_counted = json.loads(json.dumps(document))
    bad_counted["agents"][0]["estimates"]["tools_counted"] = "no"
    assert "agents[0].estimates.tools_counted.type" in wire_problems(bad_counted)

    too_many_tools = json.loads(json.dumps(document))
    too_many_tools["agents"][0]["tools"] = [{"name": f"t_{i}"} for i in range(201)]
    assert "agents[0].tools.too_many" in wire_problems(too_many_tools)

    nul_tool = json.loads(json.dumps(document))
    nul_tool["agents"][0]["tools"] = [{"name": "ok", "description": "bad\x00desc"}]
    assert "agents[0].tools[0].description.null_byte" in wire_problems(nul_tool)

    nul_prompt = json.loads(json.dumps(document))
    nul_prompt["agents"][0]["prompt"] = {"prompt_text": "bad\x00prompt"}
    assert "agents[0].prompt.prompt_text.null_byte" in wire_problems(nul_prompt)


def _make_code_project_row(code_project: str | None = None) -> Row:
    candidate = Candidate(
        entry="agent.py",
        subfolder="",
        sign="framework",
        side=False,
        builds=("langgraph",),
        build_may_stop="",
        partial=False,
        env_names=("OPENAI_API_KEY",),
        tools=1,
        prompt_files=1,
        evidence=(),
    )
    return Row(
        candidate=candidate,
        framework={"name": "langgraph", "version": None, "label": None},
        finished=True,
        found_by_ai=False,
        instrumentation="traceai",
        code_project=code_project,
    )


def test_detects_python_register_project_name(tmp_path: Path) -> None:
    (tmp_path / "agent.py").write_text(
        'from fi_instrumentation import register\nregister(project_name="billing-agent")\n',
        encoding="utf-8",
    )
    assert _detect_code_project(tmp_path, "") == "billing-agent"


def test_detects_python_register_env_default_and_prefers_env_file(
    tmp_path: Path,
) -> None:
    (tmp_path / "agent.py").write_text(
        "import os\n"
        "from fi_instrumentation import register\n"
        'register(project_name=os.getenv("FI_PROJECT_NAME", "default-proj"))\n',
        encoding="utf-8",
    )
    assert _detect_code_project(tmp_path, "") == "default-proj"

    (tmp_path / ".env.example").write_text(
        "FI_PROJECT_NAME=env-configured-proj\n",
        encoding="utf-8",
    )
    assert _detect_code_project(tmp_path, "") == "env-configured-proj"


def test_detects_js_register_project_name_and_ignores_placeholders(
    tmp_path: Path,
) -> None:
    (tmp_path / ".env.example").write_text(
        "FI_PROJECT_NAME=your-project-name\n",
        encoding="utf-8",
    )
    assert _detect_code_project(tmp_path, "") is None

    (tmp_path / "index.ts").write_text(
        'register({ projectName: "ts-support-agent" });\n',
        encoding="utf-8",
    )
    assert _detect_code_project(tmp_path, "") == "ts-support-agent"


def test_subfolder_scoping_avoids_sibling_agent_project(tmp_path: Path) -> None:
    (tmp_path / "agents" / "billing").mkdir(parents=True)
    (tmp_path / "agents" / "support").mkdir(parents=True)
    (tmp_path / "agents" / "billing" / "main.py").write_text(
        'register(project_name="billing-only")\n',
        encoding="utf-8",
    )
    (tmp_path / "agents" / "support" / "main.py").write_text(
        'register(project_name="support-only")\n',
        encoding="utf-8",
    )
    assert _detect_code_project(tmp_path, "agents/billing") == "billing-only"
    assert _detect_code_project(tmp_path, "agents/support") == "support-only"


def test_wire_row_and_schema_validate_code_project() -> None:
    agent_with = sd._wire_row(
        _make_code_project_row("support-prod"), name="support", shares=False
    )
    assert agent_with["code_project"] == "support-prod"

    agent_without = sd._wire_row(
        _make_code_project_row(None), name="support", shares=False
    )
    assert "code_project" not in agent_without

    doc = {
        "schema_version": sd.SCHEMA_VERSION,
        "status": "found",
        "commit_sha": "a" * 40,
        "agents": [agent_with],
        "truncated": False,
        "error": None,
    }
    assert wire_problems(doc) == []

    nul_doc = json.loads(json.dumps(doc))
    nul_doc["agents"][0]["code_project"] = "bad\x00proj"
    assert "agents[0].code_project.null_byte" in wire_problems(nul_doc)

    long_doc = json.loads(json.dumps(doc))
    long_doc["agents"][0]["code_project"] = "x" * 201
    assert "agents[0].code_project.too_long" in wire_problems(long_doc)


def test_nested_non_root_subfolder_excludes_deeper_agent_project(
    tmp_path: Path,
) -> None:
    (tmp_path / "agents" / "billing").mkdir(parents=True)
    (tmp_path / "agents" / "billing" / "main.py").write_text(
        'register(project_name="billing-nested")\n',
        encoding="utf-8",
    )
    (tmp_path / "agents" / "main.py").write_text(
        "def run():\n    return 1\n",
        encoding="utf-8",
    )
    all_subs = frozenset({"agents", "agents/billing"})
    deeper = _deeper_subfolders("agents", "agents/main.py", all_subs)
    assert deeper == ("billing",)
    assert _detect_code_project(tmp_path, "agents", deeper) is None


@pytest.mark.parametrize(
    ("label", "source"),
    [
        (
            "template_mid_interp",
            "register({ projectName: `support-${process.env.STAGE}-agent` });\n",
        ),
        (
            "string_concat",
            'register({ projectName: "billing-" + env });\n',
        ),
        (
            "trailing_line_comment",
            'const ok = 1; // register({ projectName: "trailing-comment" });\n',
        ),
        (
            "block_and_jsdoc_comment",
            '/**\n * register({ projectName: "jsdoc-example" })\n */\n'
            '/* register({ projectName: "block-comment" }); */\n',
        ),
    ],
)
def test_js_code_project_rejects_template_concat_and_comments(
    tmp_path: Path, label: str, source: str
) -> None:
    case_dir = tmp_path / label
    case_dir.mkdir()
    (case_dir / "ignored.ts").write_text(source, encoding="utf-8")
    assert _detect_code_project(case_dir, "") is None


def test_js_code_project_env_fallback_and_url_string_preserved(tmp_path: Path) -> None:
    env_dir = tmp_path / "env_fallback"
    env_dir.mkdir()
    (env_dir / "fallback.js").write_text(
        'const url = "https://example.com"; // comment\n'
        'const p = process.env.FI_PROJECT_NAME ?? "js-env-fallback";\n',
        encoding="utf-8",
    )
    assert _detect_code_project(env_dir, "") == "js-env-fallback"

    # // and /* inside string literals on the same line BEFORE projectName must stay intact.
    dq_dir = tmp_path / "dq_url_block_marker"
    dq_dir.mkdir()
    (dq_dir / "agent.ts").write_text(
        'register({ endpoint: "https://x/*", projectName: "p" });\n',
        encoding="utf-8",
    )
    assert _detect_code_project(dq_dir, "") == "p"

    sq_dir = tmp_path / "sq_url_line_marker"
    sq_dir.mkdir()
    (sq_dir / "agent.ts").write_text(
        "register({ endpoint: 'https://x//y', projectName: 'p2' });\n",
        encoding="utf-8",
    )
    assert _detect_code_project(sq_dir, "") == "p2"


def test_enrich_rows_static_clamps_and_skips_code_project_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fi.alk.harness import agent_scan, static_tools_prompts

    # 1. Advancing clock inside row enrichment clamps budget_seconds to
    #    min(row_budget, enrich_deadline - clock()).
    now = [0.0]
    recorded: list[float | None] = []

    def _advancing_extract(*_args: Any, **_kwargs: Any) -> tuple[list[Any], list[Any]]:
        now[0] += 2.2
        return ([], [])

    def _stub_detect(*_args: Any, **kwargs: Any) -> str | None:
        recorded.append(kwargs.get("budget_seconds"))
        return "clamped-proj"

    monkeypatch.setattr(
        static_tools_prompts, "extract_tools_and_prompts", _advancing_extract
    )
    monkeypatch.setattr(agent_scan, "_detect_code_project", _stub_detect)

    # remaining = 5.0 - 0.0 = 5.0 -> total_budget = 3.0 -> enrich_deadline = 3.0.
    # With 2 rows, row_budget = 1.5; after now advances to 2.2, remaining = 0.8 <= row_budget.
    scan = agent_scan._Scan(upload=False, source=tmp_path, deadline=5.0)
    row1 = _make_code_project_row(None)
    row2 = replace(row1, candidate=replace(row1.candidate, entry="agent2.py"))
    enriched = _enrich_rows_static(
        scan,
        [row1, row2],
        orig_subfolders={"agent.py": "", "agent2.py": ""},
        all_subfolders=frozenset(),
        clock=lambda: now[0],
    )
    assert len(recorded) == 1
    assert recorded[0] is not None
    assert recorded[0] <= 1.5
    assert recorded[0] == pytest.approx(0.8)
    assert enriched[0].code_project == "clamped-proj"

    # 2. When enrichment budget is already exhausted (remaining <= 0.0),
    #    _detect_code_project is not called at all.
    now[0] = 0.0
    recorded.clear()

    def _exhausting_extract(*_args: Any, **_kwargs: Any) -> tuple[list[Any], list[Any]]:
        now[0] += 3.5
        return ([], [])

    monkeypatch.setattr(
        static_tools_prompts, "extract_tools_and_prompts", _exhausting_extract
    )
    enriched_exhausted = _enrich_rows_static(
        scan,
        [_make_code_project_row(None)],
        orig_subfolders={"agent.py": ""},
        all_subfolders=frozenset(),
        clock=lambda: now[0],
    )
    assert recorded == []
    assert enriched_exhausted[0].code_project is None


def test_code_project_guards_value_error_enrichment_exception_and_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fi.alk.harness import agent_scan

    # 1. ast.parse ValueError is caught cleanly.
    def _raise_value_error(*_args: Any, **_kwargs: Any) -> Any:
        raise ValueError("source code string cannot contain null bytes")

    monkeypatch.setattr(agent_scan.ast, "parse", _raise_value_error)
    assert agent_scan._scan_python_code_project("x = 1\n") == (None, None)
    monkeypatch.undo()

    # 2. Deadline clamping stops scanning before reading later files.
    repo = tmp_path / "deadline_repo"
    repo.mkdir()
    (repo / "a.py").write_text("x = 1\n", encoding="utf-8")
    (repo / "b.py").write_text(
        'register(project_name="after-deadline")\n', encoding="utf-8"
    )
    ticks = iter([0.0, 0.0, 0.0, 2.0, 2.0, 2.0, 2.0])
    assert (
        _detect_code_project(
            repo, "", clock=lambda: next(ticks, 2.0), budget_seconds=1.0
        )
        is None
    )

    # 3. Unexpected exception inside _detect_code_project does not abort _enrich_rows_static.
    def _raise_runtime(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("detector boom")

    monkeypatch.setattr(agent_scan, "_detect_code_project", _raise_runtime)
    scan = agent_scan._Scan(upload=False, source=repo, deadline=100.0)
    enriched = _enrich_rows_static(
        scan,
        [_make_code_project_row(None)],
        orig_subfolders={"agent.py": ""},
        all_subfolders=frozenset(),
        clock=lambda: 0.0,
    )
    assert len(enriched) == 1
    assert enriched[0].code_project is None


def test_code_project_skips_symlinks_and_handles_null_byte_python(
    tmp_path: Path,
) -> None:
    outside = tmp_path / "outside.py"
    outside.write_text('register(project_name="escaped")\n', encoding="utf-8")
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "link.py").symlink_to(outside)
    (repo / "corrupt.py").write_bytes(b"x = 1\x00\n")
    assert _detect_code_project(repo, "") is None


def test_end_to_end_scan_emits_code_project_in_agents_json(tmp_path: Path) -> None:
    (tmp_path / "agent.py").write_text(
        'from fi_instrumentation import register\nregister(project_name="e2e-proj")\n',
        encoding="utf-8",
    )
    from fi.alk.harness.agent_scan import _Scan

    scan = _Scan(upload=False, source=tmp_path, deadline=100.0)
    row = _make_code_project_row(None)
    enriched = _enrich_rows_static(
        scan,
        [row],
        orig_subfolders={"agent.py": ""},
        all_subfolders=frozenset(),
        clock=lambda: 0.0,
    )
    _, body, dropped = _finish(enriched)
    assert dropped is False
    out_file = write_agents_json(tmp_path / "out", body)
    written = json.loads(out_file.read_text(encoding="utf-8"))
    assert written["agents"][0]["code_project"] == "e2e-proj"
    assert wire_problems(written) == []
