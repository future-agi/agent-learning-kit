"""The model an agent talks to the person with: recorded only where its name is the value written
on the line the reader cites.

The save is the gate. A name that isn't that value (not quoted, a setting's name, a key, inside a
comment) is refused with a message saying what to do, once per reading; a contract without a
model is saved exactly as before.
"""

from __future__ import annotations

import ast
import asyncio
import gc
import hashlib
import json
import os
import sys
import threading
import time
from pathlib import Path

import pytest

from fi.alk.harness import model_citation
from fi.alk.harness.contract import AgentContract
from fi.alk.harness.runtime_selection import PathLookupsSpent, path_lookup_budget
from fi.alk.harness.python_source import LARGEST_PARSED_MODULE, parsed
from fi.alk.harness.model_citation import (
    A_CREDENTIAL_NAME,
    EMPTY_NAME,
    SETTING_LEFT_OUT_NEXT_TIME,
    SETTING_SHAPE,
    a_credential_setting,
    a_credentials_default,
    a_settings_default,
    a_settings_name,
    model_problems,
    named_on,
    not_a_model_setting,
    not_looked_up,
    not_named,
    not_the_default,
    read_beside_the_model,
)
from fi.alk.harness.tools import (
    PROMPT_ASK_FROM_DEFINITION,
    PROMPT_ASK_FROM_SOURCE,
    PROMPT_ASK_UNREADABLE_DEFINITION,
    accept_contract,
    contract_tools,
)

MIB = 1024 * 1024
# How long a check this file holds to "quick" may take: it takes well under a tenth of a second
# alone, and the bound leaves room for a shared CI runner under load. A check under tracemalloc,
# which slows Python down several times over, gets its own.
QUICK_SECONDS = 1.0
QUICK_SECONDS_TRACED = 5.0
# The block-comment scans, at a quarter of what the file limit allows: the slowest takes about
# 0.06 s on a laptop, 0.65-0.87 s was read on CI, and a closer looked for once per opener takes
# minutes. CI has run up to about 14 times slower than a laptop, so the bound leaves that room.
BLOCK_SCAN_SECONDS = 5.0
FIXTURES = Path(__file__).resolve().parents[1] / "providers" / "fixtures" / "authored"


@pytest.fixture(autouse=True)
def _earlier_heap_frozen():
    """Keep a full collection of the heap the tests before this one built out of this file's
    timings: one such pass took 0.3 s inside a timed save on CI. The test's own collections still
    count."""
    gc.freeze()
    try:
        yield
    finally:
        gc.unfreeze()

NAME_CHARACTERS = (
    "model: a model name is letters, digits and . _ : / @ -; write it as it appears in the "
    "source, or leave model out"
)
PROVIDER_CHARACTERS = (
    "model: a provider is letters, digits and . _ : / @ -; write it as the source names it, or "
    "leave it out"
)
TOO_LONG = "model: name and provider are at most 255 characters"
NO_LINE = "model: give path and line, the file and the line the model's name is written on"
LONG_PATH = "model: path is too long"
REFUSED = "Not accepted. Fix all of these and call submit_contract again:\n  - "
PROMPT_LINES = (
    "system_prompt_excerpt is a quote, and system_prompt_from names no lines. If the prompt is "
    "written in the source, name its lines in system_prompt_from so it is copied whole."
)
ASKED_FOR_LINES = (
    REFUSED
    + PROMPT_LINES
    + "\n  - If any of these genuinely does not apply, submit again as is."
)


def not_a_file(path: str) -> str:
    return f"model: {path[:200]} is not a file in the source"


def unreadable(path: str) -> str:
    return (
        f"model: {path[:200]} can't be read as a file of at most 1 MiB; check the path, and cite "
        "the line in the file the name is written in"
    )


def outside(line: int, path: str, count: int) -> str:
    return f"model: line {line} is outside {path[:200]}, which has {count} lines"


def not_a_model_line(path: str, line: int) -> str:
    return (
        f"model: in a .env file, cite the line whose setting names the model (such as "
        f"OPENAI_MODEL), with the name as its value; {path} line {line} sets another setting "
        "or another value"
    )


def kept_out(path: str) -> str:
    return (
        f"model: {path} is kept out of this session because it holds credentials; cite the line "
        "in the agent's code or configuration the model is set on, or leave model out"
    )


def payload(**fields):
    return {
        "agent": "pair",
        "modality": "chat",
        "real_use_cases": ["order"],
        "tools": [{"name": "add", "args": ["item_id"]}],
        **fields,
    }


@pytest.fixture
def root(tmp_path: Path) -> Path:
    folder = tmp_path / "src"
    folder.mkdir()
    (folder / "agent.py").write_text('AGENT = "pair"\nMODEL = "gpt-4o"\n', encoding="utf-8")
    return folder


def checked(root: Path, model) -> tuple[list[str], AgentContract, float]:
    """The model check alone, under the save's budget, and how long it took."""
    contract = AgentContract.model_validate(payload(model=model))
    with path_lookup_budget():
        started = time.perf_counter()
        problems = model_problems(contract, root)
        took = time.perf_counter() - started
    return problems, contract, took


def saved(destination: Path) -> dict:
    return json.loads((destination / "contract.json").read_text(encoding="utf-8"))


def link(target: str, at: Path) -> None:
    try:
        os.symlink(target, at)
    except (OSError, NotImplementedError, AttributeError) as unable:
        pytest.skip(f"links can't be made here: {unable}")


def chain(root: Path, prefix: str, count: int) -> None:
    """Links each costing about a thousand lookups to follow, the last leading to agent.py."""
    for index in range(count):
        following = f"{prefix}{index + 1}" if index < count - 1 else "agent.py"
        link("." + "/" * 999 + following, root / f"{prefix}{index}")


def line_of(value: str, text: str) -> int:
    """The line of ``text`` that ``value`` is first written on."""
    return text.count("\n", 0, text.index(value)) + 1


def text_of(result: dict) -> str:
    return result["content"][0]["text"]


def submitter(destination: Path, source_root: Path | None = None):
    server = contract_tools(destination, source_root=source_root)
    tool = next(one for one in server.tools if one.name == "submit_contract")
    return lambda arguments: asyncio.run(tool.handler(dict(arguments)))


# A contract without a model saves and builds as before


def test_a_contract_without_a_model_saves_and_builds_as_before(tmp_path):
    from fi.alk.providers.agent import build_authored_agent

    contract = json.loads((FIXTURES / "chat_source.json").read_text(encoding="utf-8"))["contract"]

    result = accept_contract(dict(contract), tmp_path / "out")

    assert not result.get("is_error"), result
    raw = (tmp_path / "out" / "contract.json").read_bytes()
    # The bytes and hash dev writes for this contract, `workers` included since #226. Dev's later
    # defaulted fields are in the dump too: each tool's `arg_units`, `returns`, `tables_read` and
    # `tables_changed` (01d752bc, 0f11648c, e1287f3c) and `runtime.sse` (6b6f65be), all empty or
    # null here. `runtime.tool_service` is left out when null, so the bytes are dev's at 57b4d14a.
    assert hashlib.sha256(raw).hexdigest() == (
        "11c46ed8f4bddb11f2df20b73c2f22d06bdd247a186c0676dead93fd40b86a97"
    )
    assert "model" not in json.loads(raw)
    document = build_authored_agent(
        AgentContract.model_validate(json.loads(raw)).model_dump(mode="json")
    )
    # The agent document hashed over that contract (with `required: []` when `arg_required` is
    # omitted, since TH-15060).
    assert document["setup_hash"] == (
        "sh1:fcbcbf63843d861f5be5ae48161d3386c7e44d5f4562f88c23224b2cad6a8d07"
    )
    assert document["model"] is None


def test_submit_refuses_a_native_runtime_that_names_a_dockerfile(tmp_path):
    contract = json.loads((FIXTURES / "chat_source.json").read_text(encoding="utf-8"))["contract"]
    contract["runtime"] = {
        **contract["runtime"],
        "execution": "native",
        "compose_file": "",
        "service": "",
        "command": ["python", "agent.py"],
        "dockerfile": "Dockerfile",
    }
    result = accept_contract(contract, tmp_path / "out")
    assert result.get("is_error")
    assert "native cannot select a Dockerfile" in json.dumps(result)
    assert not (tmp_path / "out" / "contract.json").exists()


# No source: nothing to check the model against


def test_model_without_a_source_is_dropped(tmp_path):
    for index, model in enumerate(
        (
            {"provider": "openai", "name": "gpt-4o", "path": "agent.py", "line": 2},
            # Unchecked shapes too: with no source nothing about the model is known.
            {"name": "gpt 4o"},
        )
    ):
        destination = tmp_path / f"out{index}"

        result = accept_contract(payload(model=model), destination)

        assert not result.get("is_error"), result
        assert "model" not in saved(destination)


# The citation's shape, checked before the disk


@pytest.mark.parametrize(
    "model, expected",
    [
        pytest.param({"name": "", "path": "agent.py", "line": 2}, [EMPTY_NAME], id="empty-name"),
        pytest.param({"name": "   ", "path": "agent.py", "line": 2}, [EMPTY_NAME], id="blank-name"),
        pytest.param(
            {"name": "gpt 4o", "path": "agent.py", "line": 2},
            [NAME_CHARACTERS],
            id="name-with-a-space",
        ),
        pytest.param(
            {"name": 'gpt-4o"', "path": "agent.py", "line": 2},
            [NAME_CHARACTERS],
            id="name-with-a-quote",
        ),
        pytest.param(
            {"provider": "open\x00ai", "name": "gpt-4o", "path": "agent.py", "line": 2},
            [PROVIDER_CHARACTERS],
            id="provider-with-a-nul",
        ),
        pytest.param(
            {"provider": "http://[x", "name": "gpt-4o", "path": "agent.py", "line": 2},
            [PROVIDER_CHARACTERS],
            id="provider-url-bracket",
        ),
        pytest.param("gpt-4o", [NO_LINE], id="bare-string"),
        pytest.param(
            {"name": "a" * 256, "path": "agent.py", "line": 2}, [TOO_LONG], id="long-name"
        ),
        pytest.param(
            {"provider": "a" * 256, "name": "gpt-4o", "path": "agent.py", "line": 2},
            [TOO_LONG],
            id="long-provider",
        ),
        pytest.param({"name": "gpt-4o", "line": 2}, [NO_LINE], id="no-path"),
        pytest.param({"name": "gpt-4o", "path": "   ", "line": 2}, [NO_LINE], id="blank-path"),
        pytest.param(
            {"name": "gpt-4o", "path": "agent.py", "line": 0}, [NO_LINE], id="line-zero"
        ),
        pytest.param(
            {"name": "gpt-4o", "path": "a" * 4097, "line": 2}, [LONG_PATH], id="long-path"
        ),
    ],
)
def test_model_shape_problems(root, model, expected):
    problems, _, _ = checked(root, model)

    assert problems == expected


# The cited path must lead to a file in the source


def _parent(root: Path) -> str:
    return "../outside.py"


def _absolute_outside(root: Path) -> str:
    return str(root.parent / "outside.py")


def _link_outside(root: Path) -> str:
    link(str(root.parent / "outside.py"), root / "out.py")
    return "out.py"


def _link_to_dev_zero(root: Path) -> str:
    if not Path("/dev/zero").exists():
        pytest.skip("no /dev/zero here")
    # Only made, never read: it must be refused before anything opens it.
    link("/dev/zero", root / "zero.py")
    return "zero.py"


def _link_loop(root: Path) -> str:
    link("b.py", root / "a.py")
    link("a.py", root / "b.py")
    return "a.py"


def _nul(root: Path) -> str:
    return "agent\x00.py"


def _unwinding_chain(root: Path) -> str:
    # Each link leaves a long part behind as it unwinds, so the path grows past any limit.
    for index in range(900):
        target = f"L{index + 1}/" + "A" * 990 if index < 899 else "."
        link(target, root / f"L{index}")
    return "L0/agent.py"


@pytest.mark.parametrize(
    "cited",
    [
        pytest.param(_parent, id="parent"),
        pytest.param(_absolute_outside, id="absolute-outside"),
        pytest.param(_link_outside, id="link-outside"),
        pytest.param(_link_to_dev_zero, id="link-to-dev-zero"),
        pytest.param(_link_loop, id="link-loop"),
        pytest.param(_nul, id="nul"),
        pytest.param(_unwinding_chain, id="unwinding-chain"),
    ],
)
def test_model_path_outside_the_source_is_refused(root, cited):
    # Holds the name on the cited line, so only where the file is can refuse it.
    (root.parent / "outside.py").write_text('AGENT = "pair"\nMODEL = "gpt-4o"\n')
    path = cited(root)

    problems, _, took = checked(root, {"name": "gpt-4o", "path": path, "line": 2})

    assert problems == [not_a_file(path)]
    assert took < QUICK_SECONDS


# The save's one budget


def test_model_path_spending_the_save_budget_is_refused(tmp_path, root):
    chain(root, "E", 25)
    destination = tmp_path / "out"

    started = time.perf_counter()
    result = accept_contract(
        payload(model={"name": "gpt-4o", "path": "E0", "line": 2}),
        destination,
        source_root=root,
    )
    took = time.perf_counter() - started

    assert result.get("is_error")
    assert text_of(result) == REFUSED + str(PathLookupsSpent())
    assert not (destination / "contract.json").exists()
    assert took < QUICK_SECONDS


@pytest.mark.parametrize("links", [pytest.param(11, id="lookup-budget-real")])
def test_model_path_charged_to_the_same_budget_as_the_prompt(tmp_path, root, links):
    chain(root, "P", links)
    chain(root, "M", links)
    model = {"name": "gpt-4o", "path": "M0", "line": 2}
    # Either half alone fits the budget, so only charging both to one budget refuses them.
    alone, _, _ = checked(root, model)
    assert alone == []
    destination = tmp_path / "out"

    result = accept_contract(
        payload(
            system_prompt_from=[{"path": "P0", "start_line": 1, "end_line": 2}],
            model=model,
        ),
        destination,
        source_root=root,
    )

    assert result.get("is_error")
    assert text_of(result) == REFUSED + str(PathLookupsSpent())
    assert not (destination / "contract.json").exists()


def test_model_path_through_an_honest_link_is_kept(tmp_path, root):
    (root / "pkg").mkdir()
    (root / "pkg" / "settings.py").write_text('MODEL = "gpt-4o"\n')
    link("pkg/settings.py", root / "alias.py")
    destination = tmp_path / "out"

    result = accept_contract(
        payload(model={"provider": "openai", "name": "gpt-4o", "path": "alias.py", "line": 1}),
        destination,
        source_root=root,
    )

    assert not result.get("is_error"), result
    assert saved(destination)["model"] == {
        "provider": "openai",
        "name": "gpt-4o",
        "path": "pkg/settings.py",
        "line": 1,
    }


# The cited file must be readable, and at most 1 MiB


def _over_a_mib(root: Path) -> str:
    head = b'MODEL = "gpt-4o"\n'
    (root / "big.py").write_bytes(head + b"#" * (MIB + 1 - len(head)))
    return "big.py"


def _fifo_inside(root: Path) -> str:
    if not hasattr(os, "mkfifo"):
        pytest.skip("no FIFOs here")
    try:
        os.mkfifo(root / "pipe.py")
    except OSError as unable:
        pytest.skip(f"a FIFO can't be made here: {unable}")
    return "pipe.py"


def _directory(root: Path) -> str:
    (root / "pkg").mkdir()
    return "pkg"


def _long_component(root: Path) -> str:
    return "a" * 300


@pytest.mark.parametrize(
    "cited",
    [
        pytest.param(_over_a_mib, id="over-1-mib"),
        pytest.param(_fifo_inside, id="fifo-inside"),
        pytest.param(_directory, id="directory"),
        pytest.param(_long_component, id="long-component"),
    ],
)
def test_model_file_that_cannot_be_read_is_refused(root, cited):
    path = cited(root)
    # On a thread that can't hold the run open: a check that opens a FIFO waits on it forever.
    answer: list = []
    checking = threading.Thread(
        target=lambda: answer.append(checked(root, {"name": "gpt-4o", "path": path, "line": 1})),
        daemon=True,
    )
    checking.start()
    checking.join(timeout=5)
    assert answer, "the check did not return"
    problems, _, took = answer[0]

    assert problems == [unreadable(path)]
    assert took < QUICK_SECONDS


# The cited line must be in the file


def test_model_line_outside_the_file_is_refused(root):
    (root / "three.py").write_text('A = 1\nB = 2\nMODEL = "gpt-4o"\n')

    problems, _, _ = checked(root, {"name": "gpt-4o", "path": "three.py", "line": 4})

    assert problems == [outside(4, "three.py", 3)]


# The name must be the value written on the line


@pytest.mark.parametrize(
    "written, name",
    [
        pytest.param("abc", "", id="empty-name-direct"),
        pytest.param('MODEL = "claude"', "gpt-4o", id="absent"),
        pytest.param('model="gpt-4o-mini"', "gpt-4o", id="prefix-of-longer"),
        pytest.param('model="gpt-4o"', "o", id="inside-longer"),
        pytest.param(
            'MODEL = "llama3:8b-instruct-q4_K_M"', "llama3:8b-instruct-q4", id="underscore-suffix"
        ),
        pytest.param('model="GPT-4o"', "gpt-4o", id="case"),
        pytest.param("gpt-4o is the model", "gpt-4o", id="not-quoted"),
        # Dotted with a version, so not refused as a setting's name: refused as not written there.
        pytest.param("llm = ChatOpenAI(model=cfg.gpt4o)", "cfg.gpt4o", id="attribute"),
        pytest.param('model = "gpt-4o"  # was gpt-4o-mini', "gpt-4o-mini", id="in-a-comment"),
        pytest.param("«gpt-4o»", "gpt-4o", id="non-ascii-marks"),
        pytest.param("model = gpt_4o", "gpt_4o", id="bare-in-python"),
    ],
)
def test_model_name_not_on_the_cited_line_is_refused(root, written, name):
    if not name:
        # On a thread that can't hold the run open: a search that never moves on fails here.
        answer: list[bool] = []
        searching = threading.Thread(
            target=lambda: answer.append(named_on(written, name, config=False)), daemon=True
        )
        searching.start()
        searching.join(timeout=2)
        assert answer == [False]
        return
    (root / "named.py").write_text(f"# the model\n{written}\n", encoding="utf-8")

    problems, _, _ = checked(root, {"name": name, "path": "named.py", "line": 2})

    assert problems == [not_named(name, 2, "named.py")]


@pytest.mark.parametrize(
    "file, written, name",
    [
        pytest.param("named.py", 'model="gpt-4o"', "gpt-4o", id="quoted"),
        pytest.param("named.py", "model='gpt-4o'", "gpt-4o", id="single-quoted"),
        pytest.param("named.ts", "const model = `gpt-4o`", "gpt-4o", id="backticks"),
        pytest.param("named.yaml", "model: gpt-4o", "gpt-4o", id="line-end-in-yaml"),
        pytest.param(".env", "OPENAI_MODEL=gpt-4o", "gpt-4o", id="env-file"),
        pytest.param("named.toml", 'model = "gpt-4o"', "gpt-4o", id="toml-quoted"),
        pytest.param(
            "named.py", 'model = "openai/gpt-4o"', "openai/gpt-4o", id="with-provider-prefix"
        ),
        pytest.param(
            "named.py", 'x = "gpt-4o-mini" or "gpt-4o"', "gpt-4o", id="second-occurrence"
        ),
    ],
)
def test_model_whole_name_is_found(root, file, written, name):
    (root / file).write_text(f"# the model\n{written}\n", encoding="utf-8")

    problems, contract, _ = checked(root, {"name": name, "path": file, "line": 2})

    assert problems == []
    assert contract.model is not None and contract.model.name == name


# What is saved


def test_model_on_the_cited_line_is_saved_stripped(tmp_path, root):
    destination = tmp_path / "out"

    result = accept_contract(
        payload(
            model={
                "provider": "  openai  ",
                "name": "  gpt-4o  ",
                "path": f"  {root / 'agent.py'}  ",
                "line": 2,
            }
        ),
        destination,
        source_root=root,
    )

    assert not result.get("is_error"), result
    assert saved(destination)["model"] == {
        "provider": "openai",
        "name": "gpt-4o",
        "path": "agent.py",
        "line": 2,
    }


# One numbering of a file's lines, for the prompt and the model


@pytest.mark.parametrize(
    "written, line",
    [
        # A form feed is no line break to the reading's Read, nor to the save.
        pytest.param(b'# head\nA = 1\x0cB = 2\nMODEL = "gpt-4o"\n', 3, id="form-feed"),
        # Read as latin-1, \x85 is a line break and the model's line moves down one.
        pytest.param(b'# coding: latin-1\nA = "\x85"\nMODEL = "gpt-4o"\n', 3, id="latin-1-c1"),
    ],
)
def test_model_line_numbering_matches_the_prompt_copy(tmp_path, root, written, line):
    (root / "numbered.py").write_bytes(written)
    destination = tmp_path / "out"

    result = accept_contract(
        payload(
            system_prompt_from=[{"path": "numbered.py", "start_line": line, "end_line": line}],
            model={"name": "gpt-4o", "path": "numbered.py", "line": line},
        ),
        destination,
        source_root=root,
    )

    assert not result.get("is_error"), result
    contract = saved(destination)
    # One plain string is saved as its text. The form feed joins two statements on one line, so
    # that file doesn't parse and its lines stay as written.
    kept = 'MODEL = "gpt-4o"' if b"\x0c" in written else "gpt-4o"
    assert contract["system_prompt_excerpt"] == kept
    assert contract["model"]["line"] == line


# Crafted files


def _ace_label() -> bytes:
    written = "".join(chr(0x4E00 + index * 37) for index in range(40))
    while written:
        try:
            label = written.encode("idna")
        except UnicodeError:
            label = b""
        if label and len(label) <= 63:
            return label
        written = written[:-1]
    raise AssertionError("no ACE label")


def _filled(head: bytes, unit: bytes) -> bytes:
    return head + unit * ((MIB - len(head)) // len(unit))


def _one_line() -> bytes:
    head = b'MODEL = "gpt-4o" #'
    return head + b"x" * (MIB - len(head))


def _idna_ace() -> bytes:
    return _filled(b"# coding: idna\nMODEL = 'gpt-4o'\n", _ace_label() + b".")


def _punycode() -> bytes:
    return _filled(b"# coding: punycode\nMODEL = 'gpt-4o'\n", b"a" * 60 + b"-" + b"kva" + b"\n")


def _line_of_m() -> bytes:
    return b"m" * MIB


def _name_at_the_end() -> bytes:
    tail = b'="' + b"m" * 255 + b'"'
    return b"m" * (MIB - len(tail)) + tail


@pytest.mark.parametrize(
    "written, line, name, refused",
    [
        pytest.param(_one_line, 1, "gpt-4o", False, id="one-line-1-mib"),
        pytest.param(_idna_ace, 2, "gpt-4o", False, id="idna-ace-1-mib"),
        pytest.param(_punycode, 2, "gpt-4o", False, id="punycode-1-mib"),
        pytest.param(_line_of_m, 1, "m" * 255, True, id="long-name-on-a-line-of-it"),
        pytest.param(_name_at_the_end, 1, "m" * 255, False, id="name-at-the-end-of-a-line-of-it"),
    ],
)
def test_a_crafted_model_file_does_not_hold_up_the_save(root, written, line, name, refused):
    content = written()
    assert len(content) <= MIB
    (root / "crafted.py").write_bytes(content)

    problems, _, took = checked(root, {"name": name, "path": "crafted.py", "line": line})

    assert problems == ([not_named(name, line, "crafted.py")] if refused else [])
    assert took < QUICK_SECONDS


# Asking once for the prompt's lines


def test_a_quote_without_lines_is_asked_for_lines_once(tmp_path, root):
    destination = tmp_path / "out"
    submit = submitter(destination, root)
    quoted = payload(
        hard_constraints=["Never share a card number."],
        system_prompt_excerpt="You take orders for the cafe.",
    )

    first = submit(quoted)

    assert first.get("is_error")
    assert text_of(first) == ASKED_FOR_LINES
    assert not (destination / "contract.json").exists()

    second = submit(quoted)

    assert not second.get("is_error"), second
    assert PROMPT_LINES not in text_of(second)
    assert saved(destination)["system_prompt_excerpt"] == "You take orders for the cafe."


@pytest.mark.parametrize("alias", ["system_prompt", "prompt", "instructions"])
def test_quote_under_an_alias_is_asked_too(tmp_path, root, alias):
    destination = tmp_path / "out"
    submit = submitter(destination, root)
    quoted = payload(
        hard_constraints=["Never share a card number."],
        **{alias: "You take orders for the cafe."},
    )

    first = submit(quoted)

    assert text_of(first) == ASKED_FOR_LINES
    assert not (destination / "contract.json").exists()
    second = submit(quoted)
    assert not second.get("is_error"), second
    assert saved(destination)["system_prompt_excerpt"] == "You take orders for the cafe."


def test_lines_given_are_not_asked(tmp_path, root):
    destination = tmp_path / "out"
    submit = submitter(destination, root)

    first = submit(
        payload(
            hard_constraints=["Never share a card number."],
            system_prompt_excerpt='AGENT = "pair"',
            system_prompt_from=[{"path": "agent.py", "start_line": 1, "end_line": 2}],
        )
    )

    assert not first.get("is_error"), first
    assert PROMPT_LINES not in text_of(first)
    assert saved(destination)["system_prompt_excerpt"] == 'AGENT = "pair"\nMODEL = "gpt-4o"'


def test_no_source_is_not_asked(tmp_path):
    destination = tmp_path / "out"
    submit = submitter(destination)

    first = submit(
        payload(
            hard_constraints=["Never share a card number."],
            system_prompt_excerpt="You take orders for the cafe.",
        )
    )

    assert not first.get("is_error"), first
    assert PROMPT_LINES not in text_of(first)
    assert saved(destination)["system_prompt_excerpt"] == "You take orders for the cafe."


# The schema the model writes against


def test_submit_contract_schema_describes_model(tmp_path):
    server = contract_tools(tmp_path)
    schema = next(one for one in server.tools if one.name == "submit_contract").input_schema

    model = schema["properties"]["model"]

    assert set(model["properties"]) == {"provider", "name", "setting", "path", "line"}
    assert "required" not in model
    assert "model" not in schema["required"]


def test_saved_model_and_whole_prompt_reach_the_document(tmp_path):
    # The whole path the platform sees: the save copies the prompt's lines over the quote and
    # records the model, the build reads contract.json back, and the document carries both.
    from fi.alk.providers.agent import build_authored_agent

    source = tmp_path / "source"
    source.mkdir()
    (source / "agent.py").write_text(
        "import openai\n"
        "PROMPT = '''\n"
        "You book rides for riders.\n"
        "Never share a rider's PIN.\n"
        "Confirm the pickup before booking.\n"
        "'''\n"
        "\n"
        "client = openai.OpenAI()\n"
        'model="gpt-4o"\n'
    )
    payload = json.loads((FIXTURES / "chat_source.json").read_text())["contract"]
    payload.update(
        # A quote of the prompt's start; the named lines then send the whole of it.
        system_prompt_excerpt="You book rides for riders.",
        system_prompt_from=[{"path": "agent.py", "start_line": 3, "end_line": 5}],
        model={"provider": "openai", "name": "gpt-4o", "path": "agent.py", "line": 9},
    )
    out = tmp_path / "out"

    result = accept_contract(payload, out, source_root=source)

    assert not result.get("is_error"), result
    contract = AgentContract.model_validate(
        json.loads((out / "contract.json").read_text(encoding="utf-8"))
    ).model_dump(mode="json")
    document = build_authored_agent(contract)
    assert document["behaviour"][0]["instructions"] == (
        "You book rides for riders.\n"
        "Never share a rider's PIN.\n"
        "Confirm the pickup before booking."
    )
    assert document["model"] == {
        "provider": "openai",
        "name": "gpt-4o",
        "temperature": None,
        "max_tokens": None,
    }
    assert document["extension"]["contract"]["model"]["path"] == "agent.py"


@pytest.mark.parametrize(
    "model, said",
    [
        pytest.param(
            {"name": "gpt-5", "path": "agent.py", "line": 2},
            lambda: not_named("gpt-5", 2, "agent.py"),
            id="not-on-line",
        ),
        pytest.param(
            {"name": "gpt-4o", "path": "../outside.py", "line": 2},
            lambda: not_a_file("../outside.py"),
            id="parent",
        ),
    ],
)
def test_a_refused_model_is_not_saved(tmp_path, root, model, said):
    # The check's answer has to reach the save: a model it refuses is never written.
    (tmp_path / "outside.py").write_text('AGENT = "pair"\nMODEL = "gpt-4o"\n', encoding="utf-8")
    destination = tmp_path / "out"

    result = accept_contract(payload(model=model), destination, source_root=root)

    assert result.get("is_error")
    assert text_of(result) == REFUSED + said()
    assert not (destination / "contract.json").exists()


def test_a_quote_under_an_alias_is_not_called_missing(tmp_path, root):
    # A quote under another name is a quote: the save asks for its lines, and never says in the
    # same answer that there is no prompt at all.
    destination = tmp_path / "out"
    submit = submitter(destination, root)

    first = submit(payload(prompt="You take orders for the cafe."))

    assert text_of(first) == ASKED_FOR_LINES


# The name must be the value the model is set from, through the whole save


@pytest.mark.parametrize(
    "written, name, said",
    [
        pytest.param(
            'MODEL = os.getenv("OPENAI_MODEL")',
            "OPENAI_MODEL",
            a_settings_name("OPENAI_MODEL"),
            id="getenv-setting-name",
        ),
        pytest.param(
            "llm = ChatOpenAI(model=settings.llm_model)",
            "settings.llm_model",
            a_settings_name("settings.llm_model"),
            id="attribute",
        ),
        pytest.param('model = "gpt-4o"  # was gpt-4o-mini', "gpt-4o-mini", None, id="in-a-comment"),
    ],
)
def test_a_name_that_is_not_the_model_is_never_sent(tmp_path, root, written, name, said):
    from fi.alk.providers.agent import build_authored_agent

    (root / "llm.py").write_text(f"import os\n{written}\n", encoding="utf-8")
    destination = tmp_path / "out"

    result = accept_contract(
        payload(model={"provider": "openai", "name": name, "path": "llm.py", "line": 2}),
        destination,
        source_root=root,
    )

    assert text_of(result) == REFUSED + (said or not_named(name, 2, "llm.py"))
    assert not (destination / "contract.json").exists()
    # Left out, the model is unknown in the document rather than wrong.
    saved_without = accept_contract(payload(), destination, source_root=root)
    assert not saved_without.get("is_error"), saved_without
    contract = AgentContract.model_validate(saved(destination)).model_dump(mode="json")
    assert build_authored_agent(contract)["model"] is None


# The lines named for the prompt must hold the quote they replace

def prose(path: str) -> str:
    return (
        f"model: {path} is text (for people, or a prompt), not code or configuration; cite the line "
        "in the agent's code or configuration the model is set on, or leave model out"
    )


def lines_alone(named: str, quote: str, *, short: bool = False) -> str:
    outcome = (
        "the lines are recorded as unconfirmed and no prompt is saved, since that quote is too "
        "short to stand for it"
        if short
        else "the quote is kept and the lines are recorded as unconfirmed"
    )
    return (
        f"system_prompt_from: the lines named ({named}) don't hold the quote you gave before "
        f"({' '.join(quote.split())[:80]}); if these lines are the prompt, quote them word for "
        f"word in system_prompt_excerpt, with ... where you leave text out. If they are refused "
        f"again against it, {outcome}"
    )


def not_the_quote(named: str) -> str:
    return (
        f"system_prompt_from: the lines named ({named}) don't hold system_prompt_excerpt; quote "
        "the prompt word for word, with ... where you leave text out, and name the lines it is "
        "written on"
    )


@pytest.mark.parametrize(
    "quote, lines, refused, kept",
    [
        pytest.param(
            "You are pair, a helpful assistant.", (1, 2), True, None, id="wrong-lines"
        ),
        pytest.param(
            "You are pair,\n   a helpful   assistant who books",
            (3, 3),
            False,
            "You are pair, a helpful assistant who books tables.",
            id="same-text-other-spacing",
        ),
        pytest.param(
            "",
            (1, 2),
            False,
            'import os\nDB = "x"',
            id="no-quote",
        ),
    ],
)
def test_named_lines_must_contain_the_quote(tmp_path, root, quote, lines, refused, kept):
    (root / "prompt.py").write_text(
        'import os\nDB = "x"\nPROMPT = """You are pair, a helpful assistant who books tables."""\n',
        encoding="utf-8",
    )
    destination = tmp_path / "out"
    fields = {
        "hard_constraints": ["Be polite."],
        "system_prompt_from": [{"path": "prompt.py", "start_line": lines[0], "end_line": lines[1]}],
    }
    if quote:
        fields["system_prompt_excerpt"] = quote

    result = accept_contract(payload(**fields), destination, source_root=root)

    if refused:
        assert text_of(result) == REFUSED + not_the_quote(f"prompt.py {lines[0]}-{lines[1]}")
        assert not (destination / "contract.json").exists()
    else:
        assert not result.get("is_error"), result
        assert saved(destination)["system_prompt_excerpt"] == kept


def test_an_unreadable_prompt_file_is_refused_not_raised(tmp_path, root):
    locked = root / "locked.py"
    locked.write_text('PROMPT = "Be polite."\n', encoding="utf-8")
    locked.chmod(0)
    try:
        if os.access(locked, os.R_OK):
            pytest.skip("this user can read a file with no permissions")
        result = accept_contract(
            payload(
                hard_constraints=["Be polite."],
                system_prompt_from=[{"path": "locked.py", "start_line": 1, "end_line": 1}],
            ),
            tmp_path / "out",
            source_root=root,
        )
    finally:
        locked.chmod(0o644)

    assert text_of(result) == (
        REFUSED + "system_prompt_from[0]: locked.py is not a file in the source"
    )


# Nudges come one at a time, and a wrong citation is refused once


def test_one_prompt_nudge_at_a_time(tmp_path, root):
    destination = tmp_path / "out"
    submit = submitter(destination, root)

    first = submit(payload())
    assert first.get("is_error")
    assert PROMPT_ASK_FROM_SOURCE in text_of(first)
    assert "name its lines in system_prompt_from" in text_of(first)

    second = submit(payload(system_prompt_excerpt="You take orders for the cafe."))

    assert not second.get("is_error"), second
    assert PROMPT_LINES not in text_of(second)
    assert saved(destination)["system_prompt_excerpt"] == "You take orders for the cafe."


_LEFT_OUT_NEXT_TIME = "model: if the model is refused again, it is left out"


def test_a_wrong_citation_is_refused_once_then_dropped(tmp_path, root):
    destination = tmp_path / "out"
    submit = submitter(destination, root)
    wrong = payload(
        hard_constraints=["Be polite."],
        model={"provider": "openai", "name": "gpt-5", "path": "agent.py", "line": 2},
    )

    first = submit(wrong)

    assert text_of(first) == (
        REFUSED + not_named("gpt-5", 2, "agent.py") + "\n  - " + _LEFT_OUT_NEXT_TIME
    )
    assert not (destination / "contract.json").exists()

    second = submit(wrong)

    assert not second.get("is_error"), second
    assert "model" not in saved(destination)


def test_accept_contract_refuses_a_wrong_citation_every_time(tmp_path, root):
    wrong = payload(model={"provider": "openai", "name": "gpt-5", "path": "agent.py", "line": 2})

    for _ in range(2):
        result = accept_contract(wrong, tmp_path / "out", source_root=root)
        assert text_of(result) == REFUSED + not_named("gpt-5", 2, "agent.py")
    assert not (tmp_path / "out" / "contract.json").exists()


@pytest.mark.parametrize(
    "written, name",
    [
        pytest.param("model: gpt-4o-mini", "gpt-4o", id="longer-on-the-right"),
        pytest.param("model: ollama:llama3", "llama3", id="longer-on-the-left"),
        pytest.param("model: azure-gpt-4o", "gpt-4o", id="longer-on-the-left-after-a-dash"),
    ],
)
def test_a_bare_value_in_a_configuration_file_must_be_whole(root, written, name):
    # Written bare after a key, the value has no quotes to end it: the name's own edges do.
    (root / "llm.yaml").write_text(f"provider: openai\n{written}\n", encoding="utf-8")

    problems, _, _ = checked(root, {"name": name, "path": "llm.yaml", "line": 2})

    assert problems == [not_named(name, 2, "llm.yaml")]


# A configuration file's bare value is found in about one pass over the line


def test_a_crafted_configuration_line_does_not_hold_up_the_check(root):
    (root / "crafted.yaml").write_bytes(b"a " * (MIB // 2))

    problems, _, took = checked(root, {"name": "a", "path": "crafted.yaml", "line": 1})

    assert problems == [not_named("a", 1, "crafted.yaml")]
    assert took < QUICK_SECONDS


# Names a setting goes by are not models, written in any case


@pytest.mark.parametrize(
    "file, written, name",
    [
        pytest.param("llm.py", 'MODEL = os.getenv("openai_model")', "openai_model", id="lowercase-env"),
        pytest.param("llm.py", 'MODEL = config["model_name"]', "model_name", id="subscript"),
        pytest.param("llm.py", 'MODEL = cfg.get("model")', "model", id="generic-word"),
        pytest.param("llm.json", '{"llm_model": "gpt-4o"}', "llm_model", id="json-key"),
        pytest.param(
            "llm.py", 'MODEL = os.getenv("OPENAI_MODEL_V2")', "OPENAI_MODEL_V2", id="capitals-with-a-digit"
        ),
    ],
)
def test_a_setting_name_is_not_a_model(root, file, written, name):
    (root / file).write_text(f"# settings\n{written}\n", encoding="utf-8")

    problems, _, _ = checked(root, {"name": name, "path": file, "line": 2})

    assert problems == [a_settings_name(name)]


def test_a_quoted_key_is_not_a_value(root):
    (root / "llm.json").write_text('{"gpt-4o": true}\n', encoding="utf-8")

    problems, _, _ = checked(root, {"name": "gpt-4o", "path": "llm.json", "line": 1})

    assert problems == [not_named("gpt-4o", 1, "llm.json")]


# A value in a comment is not the model


@pytest.mark.parametrize(
    "file, written, name",
    [
        pytest.param("llm.py", '# model = "gpt-3.5-turbo"', "gpt-3.5-turbo", id="commented-out"),
        pytest.param("llm.yaml", "# model: gpt-3.5-turbo", "gpt-3.5-turbo", id="yaml-comment"),
        pytest.param("llm.ts", '// const model = "gpt-3.5-turbo"', "gpt-3.5-turbo", id="slashes"),
        pytest.param(
            "llm.py", 'model = "gpt-4o"  # was "gpt-4o-mini"', "gpt-4o-mini", id="trailing-comment"
        ),
    ],
)
def test_a_value_in_a_comment_is_not_the_model(root, file, written, name):
    (root / file).write_text(f"# settings\n{written}\n", encoding="utf-8")

    problems, _, _ = checked(root, {"name": name, "path": file, "line": 2})

    assert problems == [not_named(name, 2, file)]


@pytest.mark.parametrize(
    "file, written, name",
    [
        pytest.param("Dockerfile", "ENV MODEL=gpt-4o", "gpt-4o", id="dockerfile-env"),
        pytest.param("run.sh", "export MODEL=gpt-4o", "gpt-4o", id="shell-export"),
        pytest.param("env.example", "MODEL=gpt-4o", "gpt-4o", id="env-example"),
        pytest.param("models.yaml", "  - gpt-4o", "gpt-4o", id="yaml-list-item"),
        pytest.param("llm.py", 'model = "2024"', "2024", id="digits-only"),
        pytest.param("llm.py", 'model = "gpt-4o"  # the default', "gpt-4o", id="before-a-comment"),
        pytest.param("llm.ts", 'const model = prod ? "gpt-4o" : "gpt-4o-mini"', "gpt-4o", id="ternary"),
        pytest.param("run.sh", "  --model=gpt-4o \\", "gpt-4o", id="shell-flag"),
        pytest.param("llm.py", 'client(**{"model": "gpt-4o"})', "gpt-4o", id="splatted-dict"),
        pytest.param("llm.py", '    *rest, model="gpt-4o")', "gpt-4o", id="star-args"),
    ],
)
def test_more_honest_lines_are_found(root, file, written, name):
    (root / file).write_text(f"# settings\n{written}\n", encoding="utf-8")

    problems, contract, _ = checked(root, {"name": name, "path": file, "line": 2})

    assert problems == []
    assert contract.model is not None and contract.model.name == name


# Model and deployment ids are not settings; settings in any spelling still are


@pytest.mark.parametrize(
    "written, name",
    [
        pytest.param('DEPLOYMENT = "GPT4"', "GPT4", id="azure-gpt4"),
        pytest.param('DEPLOYMENT = "GPT4O"', "GPT4O", id="azure-gpt4o"),
        pytest.param('DEPLOYMENT = "GPT35TURBO"', "GPT35TURBO", id="azure-gpt35turbo"),
        pytest.param('MODEL = "O1"', "O1", id="capital-o1"),
        pytest.param('MODEL = "mistral_large"', "mistral_large", id="mistral-large"),
        pytest.param('MODEL = "command_r_plus"', "command_r_plus", id="command-r-plus"),
        pytest.param('MODEL = "nova_pro"', "nova_pro", id="nova-pro"),
        pytest.param('MODEL = "text_bison"', "text_bison", id="text-bison"),
        pytest.param('DEPLOYMENT = "gpt4o-deployment"', "gpt4o-deployment", id="named-deployment"),
        # The model is a first argument here, as for any call that isn't a lookup.
        pytest.param('llm = genai.GenerativeModel("gemini-pro")', "gemini-pro", id="first-argument"),
        pytest.param("llm = GenerativeModel('gemini-1.5-flash')", "gemini-1.5-flash", id="first-argument-single-quotes"),
    ],
)
def test_real_model_ids_are_not_settings(root, written, name):
    (root / "llm.py").write_text(f"# the model\n{written}\n", encoding="utf-8")

    problems, contract, _ = checked(root, {"name": name, "path": "llm.py", "line": 2})

    assert problems == []
    assert contract.model is not None and contract.model.name == name


@pytest.mark.parametrize(
    "written, name",
    [
        pytest.param('MODEL = os.getenv("OPENAI_MODEL_V2")', "OPENAI_MODEL_V2", id="capitals"),
        pytest.param('m = Field(default="gpt-4o", env="AZURE_OPENAI_DEPLOYMENT")', "AZURE_OPENAI_DEPLOYMENT", id="quoted-env-var-value"),
        pytest.param('m = Field(env="AGENT_BRAIN")', "AGENT_BRAIN", id="capitals-without-a-setting-word"),
        pytest.param('VAR = "llm_model"', "llm_model", id="snake-case"),
        pytest.param('VAR = "openai_model_v2"', "openai_model_v2", id="snake-case-with-a-digit"),
        pytest.param('VAR = "api_key"', "api_key", id="a-key"),
        pytest.param('VAR = "agent_name"', "agent_name", id="a-name"),
        pytest.param('VAR = "use_default"', "use_default", id="a-default"),
        pytest.param('VAR = "search_engine"', "search_engine", id="an-engine"),
        pytest.param('VAR = "cloud_provider"', "cloud_provider", id="a-provider"),
        pytest.param('VAR = "prod_env"', "prod_env", id="an-env"),
        pytest.param('VAR = "deployment_id"', "deployment_id", id="an-id"),
        pytest.param('VAR = "openai.chat"', "openai.chat", id="dotted-without-a-setting-word"),
        pytest.param('VAR = "model-name"', "model-name", id="kebab-case"),
        pytest.param('model = this.config.get<string>("openai.model");', "openai.model", id="dotted-get-generic"),
        pytest.param('model = configService.getOrThrow("llm.model");', "llm.model", id="dotted-get-or-throw"),
        pytest.param("$model = config('services.openai.model');", "services.openai.model", id="dotted-config"),
        pytest.param('MODEL = env.str("llm.model")', "llm.model", id="dotted-env-str"),
        pytest.param('model = props.getProperty("llm.model");', "llm.model", id="dotted-get-property"),
        pytest.param('MODEL = os.environ.get ("llm.model")', "llm.model", id="dotted-space-before-the-bracket"),
    ],
)
def test_settings_in_any_spelling_are_not_models(root, written, name):
    (root / "llm.py").write_text(f"# the model\n{written}\n", encoding="utf-8")

    problems, _, _ = checked(root, {"name": name, "path": "llm.py", "line": 2})

    assert problems == [a_settings_name(name)]


# Comments are found outside strings only, with or without spaces


@pytest.mark.parametrize(
    "file, written, name",
    [
        pytest.param("llm.py", '{"a": "Agent #1", "model": "gpt-4o"}', "gpt-4o", id="hash-in-a-string"),
        pytest.param("llm.js", 'url = "http://x //y"; m = "gpt-4o"', "gpt-4o", id="slashes-in-a-string"),
        pytest.param("llm.js", 'note = "a /* b"; m = "gpt-4o"', "gpt-4o", id="block-start-in-a-string"),
        pytest.param("llm.py", 'm = "it\\"s #1"; model = "gpt-4o"', "gpt-4o", id="escaped-quote-in-a-string"),
        pytest.param("run.sh", 'python run.py --model "gpt-4o"', "gpt-4o", id="a-flag-is-not-sql"),
        pytest.param("run.sh", 'echo $#; MODEL="gpt-4o"', "gpt-4o", id="shell-count"),
        pytest.param("index.html", '<b>Tom &#38; Jerry</b> <i model="gpt-4o">', "gpt-4o", id="html-character"),
    ],
)
def test_comment_markers_inside_strings_do_not_hide_the_model(root, file, written, name):
    (root / file).write_text(f"# settings\n{written}\n", encoding="utf-8")

    problems, contract, _ = checked(root, {"name": name, "path": file, "line": 2})

    assert problems == []
    assert contract.model is not None and contract.model.name == name


@pytest.mark.parametrize(
    "file, written, name",
    [
        pytest.param("llm.js", 'x = 1;// "gpt-4o"', "gpt-4o", id="slashes-without-a-space"),
        pytest.param("llm.py", 'x=1#"gpt-4o"', "gpt-4o", id="hash-without-a-space"),
        pytest.param("llm.sql", "select 1 -- 'gpt-4o'", "gpt-4o", id="sql"),
        pytest.param("llm.sql", "-- model 'gpt-4o'", "gpt-4o", id="sql-line"),
        pytest.param("llm.sql", "select 1--'gpt-4o'", "gpt-4o", id="sql-without-spaces"),
        pytest.param("init.lua", "x = a--'gpt-4o'", "gpt-4o", id="lua"),
        pytest.param("llm.ts", '    * model: "gpt-4o"', "gpt-4o", id="block-comment-middle"),
        pytest.param("llm.ts", 'x = 1; /* "gpt-4o" */', "gpt-4o", id="block-comment-after-code"),
        pytest.param("index.html", '<!-- "gpt-4o" -->', "gpt-4o", id="markup"),
    ],
)
def test_comments_without_spaces_are_comments(root, file, written, name):
    (root / file).write_text(f"# settings\n{written}\n", encoding="utf-8")

    problems, _, _ = checked(root, {"name": name, "path": file, "line": 2})

    assert problems == [not_named(name, 2, file)]


# Prose names models, it doesn't set them


@pytest.mark.parametrize(
    "file, written",
    [
        pytest.param("README.md", "This agent uses `gpt-4o` (we tried `claude-3-opus`)", id="readme"),
        pytest.param("README.md", "| fallback | `claude-3-opus` |", id="table-cell"),
        pytest.param("README.md", 'This agent uses "gpt-4o" (we tried "claude-3-opus")', id="straight-quotes"),
        pytest.param("README.md", '* default model: "claude-3-opus"', id="list-item"),
        pytest.param("notes.txt", "tried `claude-3-opus`", id="text"),
        pytest.param("index.rst", "uses `claude-3-opus` here", id="rst"),
        pytest.param("guide.markdown", 'model: "claude-3-opus"', id="markdown"),
        pytest.param("guide.adoc", 'model: "claude-3-opus"', id="asciidoc"),
        pytest.param("page.mdx", 'model: "claude-3-opus"', id="mdx"),
        pytest.param("README", 'model: "claude-3-opus"', id="readme-without-a-suffix"),
    ],
)
def test_prose_files_hold_no_model(root, file, written):
    (root / file).write_text(f"# notes\n{written}\n", encoding="utf-8")

    problems, _, _ = checked(root, {"name": "claude-3-opus", "path": file, "line": 2})

    assert problems == [prose(file)]


def test_backticks_in_code_are_values(root):
    (root / "llm.ts").write_text("// the model\nconst model = `claude-3-opus`;\n", encoding="utf-8")

    problems, _, _ = checked(root, {"name": "claude-3-opus", "path": "llm.ts", "line": 2})

    assert problems == []


@pytest.mark.parametrize(
    "file, written",
    [
        pytest.param("Makefile", "MODEL ?= gpt-4o", id="makefile"),
        pytest.param("rules.mk", "MODEL := gpt-4o", id="make-include"),
        pytest.param(".flaskenv", "MODEL=gpt-4o", id="flaskenv"),
    ],
)
def test_more_configuration_forms(root, file, written):
    (root / file).write_text(f"# settings\n{written}\n", encoding="utf-8")

    problems, contract, _ = checked(root, {"name": "gpt-4o", "path": file, "line": 2})

    assert problems == []
    assert contract.model is not None and contract.model.name == "gpt-4o"


def test_a_shell_default_is_only_found_in_configuration(root):
    (root / "llm.py").write_text('# the model\nx = ${MODEL:-gpt-4o}\n', encoding="utf-8")

    problems, _, _ = checked(root, {"name": "gpt-4o", "path": "llm.py", "line": 2})

    assert problems == [not_named("gpt-4o", 2, "llm.py")]


# The reader never waits on a pipe, and leaves a trace when it can't read


def test_a_pipe_is_not_waited_on(tmp_path):
    from fi.alk.harness.model_citation import read_source

    if not hasattr(os, "mkfifo"):
        pytest.skip("no named pipes here")
    pipe = tmp_path / "pipe"
    os.mkfifo(pipe)
    answer: list[bytes | None] = []
    reading = threading.Thread(target=lambda: answer.append(read_source(pipe, 10)), daemon=True)
    reading.start()
    reading.join(timeout=2)

    assert answer == [None]


def test_a_file_read_in_short_pieces_is_read_whole(tmp_path, monkeypatch):
    from fi.alk.harness import model_citation

    (tmp_path / "agent.py").write_bytes(b"x" * 100)
    real_read = os.read
    monkeypatch.setattr(model_citation.os, "read", lambda fd, n: real_read(fd, min(n, 7)))

    assert model_citation.read_source(tmp_path / "agent.py", 50) == b"x" * 51
    assert model_citation.read_source(tmp_path / "agent.py", 200) == b"x" * 100


def test_an_unreadable_file_is_logged_without_its_content(tmp_path, caplog):
    from fi.alk.harness.model_citation import read_source

    locked = tmp_path / "locked.py"
    locked.write_text('SECRET = "do-not-log"\n', encoding="utf-8")
    locked.chmod(0)
    try:
        if os.access(locked, os.R_OK):
            pytest.skip("this user can read a file with no permissions")
        with caplog.at_level("INFO", logger="fi.alk.harness.model_citation"):
            assert read_source(locked, 100) is None
    finally:
        locked.chmod(0o600)

    assert [record.getMessage() for record in caplog.records] == [
        "source file not read (PermissionError)"
    ]
    assert str(locked) not in caplog.text
    assert "do-not-log" not in caplog.text


def test_a_link_put_in_place_of_the_file_is_not_followed(tmp_path):
    from fi.alk.harness.model_citation import read_source

    (tmp_path / "outside.py").write_text("SECRET\n", encoding="utf-8")
    link("outside.py", tmp_path / "agent.py")

    assert read_source(tmp_path / "agent.py", 100) is None


def test_mismatched_quotes_are_not_a_value(root):
    (root / "llm.py").write_text("# settings\nmodel = \"gpt-4o'\n", encoding="utf-8")

    problems, _, _ = checked(root, {"name": "gpt-4o", "path": "llm.py", "line": 2})

    assert problems == [not_named("gpt-4o", 2, "llm.py")]


# The quote is compared by its letters, so honest ways of writing a prompt fit


@pytest.mark.parametrize(
    "file, written, kept",
    [
        # A Python prompt that is one plain string is saved as its text.
        pytest.param(
            "prompt.py",
            'PROMPT = ("You are pair, "\n    "a helpful assistant who books tables.")',
            "You are pair, a helpful assistant who books tables.",
            id="string-pieces",
        ),
        pytest.param(
            "prompt.py",
            'PROMPT = "You are pair,\\na helpful assistant who books tables."',
            "You are pair,\na helpful assistant who books tables.",
            id="escaped-newline",
        ),
        pytest.param(
            "prompt.json",
            '{"prompt": "You are pair,\\na helpful assistant who books tables."}',
            '{"prompt": "You are pair,\\na helpful assistant who books tables."}',
            id="json",
        ),
    ],
)
def test_honest_prompt_forms_hold_the_quote(tmp_path, root, file, written, kept):
    (root / file).write_text(written + "\n", encoding="utf-8")
    count = len(written.splitlines())
    destination = tmp_path / "out"

    result = accept_contract(
        payload(
            hard_constraints=["Be polite."],
            system_prompt_excerpt="You are pair, a helpful assistant who books tables.",
            system_prompt_from=[{"path": file, "start_line": 1, "end_line": count}],
        ),
        destination,
        source_root=root,
    )

    assert not result.get("is_error"), result
    assert saved(destination)["system_prompt_excerpt"] == kept


_LONG_PROMPT = "You are pair, a helpful assistant who books tables for guests. " * 4


@pytest.mark.parametrize(
    "quote, refused",
    [
        # A quote that says where it trails off fits.
        pytest.param(_LONG_PROMPT[:120] + " ...", False, id="trails-off-with-dots"),
        # The start matches and the rest differs: every part of the quote must be in the lines.
        pytest.param(_LONG_PROMPT[:120] + " and something else entirely", True, id="differs-late"),
        # The quote differs from the lines near its start.
        pytest.param("You are pair, a helpful assistant who books rooms for guests.", True, id="differs-early"),
        # The lines hold the quote's start but are shorter than the quote.
        pytest.param(_LONG_PROMPT * 3, True, id="lines-shorter-than-the-quote"),
    ],
)
def test_the_quote_window(tmp_path, root, quote, refused):
    (root / "prompt.py").write_text(f'PROMPT = """{_LONG_PROMPT}"""\n', encoding="utf-8")
    destination = tmp_path / "out"

    result = accept_contract(
        payload(
            hard_constraints=["Be polite."],
            system_prompt_excerpt=quote,
            system_prompt_from=[{"path": "prompt.py", "start_line": 1, "end_line": 1}],
        ),
        destination,
        source_root=root,
    )

    if refused:
        assert text_of(result) == REFUSED + not_the_quote("prompt.py 1-1")
    else:
        assert not result.get("is_error"), result


def test_lines_refused_twice_leave_the_quote(tmp_path, root):
    (root / "prompt.py").write_text('import os\nDB = "x"\n', encoding="utf-8")
    destination = tmp_path / "out"
    submit = submitter(destination, root)
    wrong = payload(
        hard_constraints=["Be polite."],
        system_prompt_excerpt="You are pair, a helpful assistant.",
        system_prompt_from=[{"path": "prompt.py", "start_line": 1, "end_line": 2}],
    )

    first = submit(wrong)

    assert text_of(first) == (
        REFUSED
        + not_the_quote("prompt.py 1-2")
        + "\n  - system_prompt_from: lines named later are checked against this quote until you "
        "give another; a later mismatch records the lines as unconfirmed and keeps the quote, "
        "or saves no prompt if the quote has fewer than 16 letters"
    )
    second = submit(wrong)
    assert not second.get("is_error"), second
    assert saved(destination)["system_prompt_excerpt"] == "You are pair, a helpful assistant."
    assert saved(destination)["system_prompt_from"] == []
    assert saved(destination)["unconfirmed_prompt_from"] == wrong["system_prompt_from"]


# Every piece of the quote must be in the lines named, in order

_BOOKING = (
    "import os\n"
    "import json\n"
    "from acme.tools import book\n"
    "from acme.tools import cancel\n"
    "\n"
    "PROMPT = (\n"
    '    "You are Acme\'s booking agent. "\n'
    '    "Help guests book tables. "\n'
    '    "Never share other guests\' bookings. "\n'
    '    "Confirm every booking before saving it. "\n'
    '    "Be warm and brief."\n'
    ")\n"
)
_BOOKING_QUOTE = (
    "You are Acme's booking agent. Help guests book tables. Never share other guests' bookings. "
    "Confirm every booking before saving it. Be warm and brief."
)


@pytest.mark.parametrize(
    "quote, lines, refused",
    [
        # Starting early pads the range, but its last line is still missing.
        pytest.param(_BOOKING_QUOTE, (1, 10), True, id="starts-early-stops-short"),
        pytest.param(_BOOKING_QUOTE, (6, 12), False, id="the-prompt"),
        pytest.param("You are Acme's booking agent. ... Be warm and brief.", (6, 12), False, id="elided"),
        pytest.param("You are Acme's booking agent. ... Be warm and brief.", (1, 10), True, id="elided-stops-short"),
        pytest.param("Be warm and brief. ... You are Acme's booking agent.", (6, 12), True, id="out-of-order"),
        pytest.param("You are Acme's booking agent. [...] Be warm and brief.", (6, 12), False, id="bracketed-dots"),
        pytest.param("You are Acme's booking agent. … Be warm and brief.", (6, 12), False, id="ellipsis-character"),
        pytest.param("YOU ARE ACME'S BOOKING AGENT. ... BE WARM AND BRIEF.", (6, 12), False, id="case"),
        pytest.param("... Confirm every booking before saving it. Be warm and brief.", (6, 12), False, id="starts-with-dots"),
        pytest.param("...", (1, 4), False, id="only-dots"),
        # One line can't hold a piece the quote has twice.
        pytest.param("Be warm and brief. ... Be warm and brief.", (6, 12), True, id="a-piece-twice"),
    ],
)
def test_a_range_that_stops_short_is_refused(tmp_path, root, quote, lines, refused):
    (root / "agent.py").write_text(_BOOKING, encoding="utf-8")
    destination = tmp_path / "out"

    result = accept_contract(
        payload(
            hard_constraints=["Be polite."],
            system_prompt_excerpt=quote,
            system_prompt_from=[{"path": "agent.py", "start_line": lines[0], "end_line": lines[1]}],
        ),
        destination,
        source_root=root,
    )

    if refused:
        assert text_of(result) == REFUSED + not_the_quote(f"agent.py {lines[0]}-{lines[1]}")
    else:
        assert not result.get("is_error"), result
        copied = "\n".join(_BOOKING.splitlines()[lines[0] - 1 : lines[1]])
        # The prompt's own lines are one plain string, saved as its text.
        kept = _BOOKING_QUOTE if lines == (6, 12) else copied
        assert saved(destination)["system_prompt_excerpt"] == kept


@pytest.mark.parametrize(
    "written, quote",
    [
        # Each is one plain string: saved as its text, the value after PROMPT =.
        pytest.param('PROMPT = "Book at Tom &amp; Jerry\'s diner tonight"', "Book at Tom & Jerry's diner tonight", id="entity-in-the-source"),
        pytest.param('PROMPT = "Book at Tom & Jerry\'s diner tonight"', "Book at Tom &amp; Jerry's diner tonight", id="entity-in-the-quote"),
        pytest.param('PROMPT = "Order a caf\u00e9 and wait for the bill"', "Order a cafe\u0301 and wait for the bill", id="decomposed-accent"),
    ],
)
def test_an_honest_quote_in_another_form_fits(tmp_path, root, written, quote):
    (root / "prompt.py").write_text(written + "\n", encoding="utf-8")
    destination = tmp_path / "out"

    result = accept_contract(
        payload(
            hard_constraints=["Be polite."],
            system_prompt_excerpt=quote,
            system_prompt_from=[{"path": "prompt.py", "start_line": 1, "end_line": 1}],
        ),
        destination,
        source_root=root,
    )

    assert not result.get("is_error"), result
    assert (
        saved(destination)["system_prompt_excerpt"] == written.split(" = ", 1)[1][1:-1]
    )


def test_lines_sent_without_the_refused_quote_are_still_checked(tmp_path, root):
    (root / "agent.py").write_text(_BOOKING, encoding="utf-8")
    destination = tmp_path / "out"
    submit = submitter(destination, root)
    imports = [{"path": "agent.py", "start_line": 1, "end_line": 4}]

    first = submit(
        payload(
            hard_constraints=["Be polite."],
            system_prompt_excerpt=_BOOKING_QUOTE,
            system_prompt_from=imports,
        )
    )
    assert text_of(first).startswith(REFUSED + not_the_quote("agent.py 1-4"))

    # The quote left out: the imports are still checked against it, asked about once more...
    second = submit(payload(hard_constraints=["Be polite."], system_prompt_from=imports))
    assert text_of(second) == REFUSED + lines_alone("agent.py 1-4", _BOOKING_QUOTE)
    assert not (destination / "contract.json").exists()

    # ... and then the quote is what's sent, with the lines on record as unconfirmed.
    third = submit(payload(hard_constraints=["Be polite."], system_prompt_from=imports))
    assert not third.get("is_error"), third
    assert saved(destination)["system_prompt_excerpt"] == _BOOKING_QUOTE
    assert saved(destination)["system_prompt_from"] == []
    assert saved(destination)["unconfirmed_prompt_from"] == imports


def test_the_right_lines_after_a_refusal_are_copied(tmp_path, root):
    (root / "agent.py").write_text(_BOOKING, encoding="utf-8")
    destination = tmp_path / "out"
    submit = submitter(destination, root)

    first = submit(
        payload(
            hard_constraints=["Be polite."],
            system_prompt_excerpt=_BOOKING_QUOTE,
            system_prompt_from=[{"path": "agent.py", "start_line": 1, "end_line": 4}],
        )
    )
    assert first.get("is_error"), first

    second = submit(
        payload(
            hard_constraints=["Be polite."],
            system_prompt_from=[{"path": "agent.py", "start_line": 6, "end_line": 12}],
        )
    )
    assert not second.get("is_error"), second
    assert saved(destination)["system_prompt_excerpt"] == _BOOKING_QUOTE


def test_a_new_quote_replaces_the_refused_one(tmp_path, root):
    (root / "agent.py").write_text(_BOOKING, encoding="utf-8")
    destination = tmp_path / "out"
    submit = submitter(destination, root)

    first = submit(
        payload(
            hard_constraints=["Be polite."],
            system_prompt_excerpt="You are pair, a helpful assistant.",
            system_prompt_from=[{"path": "agent.py", "start_line": 1, "end_line": 4}],
        )
    )
    assert first.get("is_error"), first

    second = submit(
        payload(
            hard_constraints=["Be polite."],
            system_prompt_excerpt=_BOOKING_QUOTE,
            system_prompt_from=[{"path": "agent.py", "start_line": 6, "end_line": 12}],
        )
    )
    assert not second.get("is_error"), second
    assert saved(destination)["system_prompt_excerpt"] == _BOOKING_QUOTE


def test_a_quote_of_many_pieces_does_not_hold_up_the_check(root):
    from fi.alk.harness.model_citation import quote_problem

    copied = "a" * MIB
    started = time.perf_counter()
    answer = quote_problem("a ... " * 50_000 + "b", copied, "agent.py 1-1")
    took = time.perf_counter() - started

    assert answer is not None
    assert took < QUICK_SECONDS


# A prompt written with Python string prefixes holds its quote


@pytest.mark.parametrize(
    "written",
    [
        pytest.param('PROMPT = ("You are pair, " f"a helpful assistant who books tables.")', id="f-string-piece"),
        pytest.param('PROMPT = ("You are pair, " r"a helpful assistant who books tables.")', id="raw-piece"),
        pytest.param("PROMPT = ('You are pair, ' rb'a helpful assistant who books tables.')", id="two-letter-prefix"),
        pytest.param('PROMPT = ("You are pair, " F"a helpful assistant who books tables.")', id="capital-prefix"),
        pytest.param('PROMPT = f"You are pair, " "a helpful assistant who books tables."', id="prefix-on-the-first-piece"),
        pytest.param('PROMPT = (u"You are pair, " fr"a helpful assistant who books tables.")', id="u-and-fr"),
    ],
)
def test_a_prompt_with_string_prefixes_holds_the_quote(tmp_path, root, written):
    (root / "prompt.py").write_text(written + "\n", encoding="utf-8")
    destination = tmp_path / "out"

    result = accept_contract(
        payload(
            hard_constraints=["Be polite."],
            system_prompt_excerpt="You are pair, a helpful assistant who books tables.",
            system_prompt_from=[{"path": "prompt.py", "start_line": 1, "end_line": 1}],
        ),
        destination,
        source_root=root,
    )

    assert not result.get("is_error"), result
    # A plain string with any prefix but bytes is saved as its text; bytes beside text doesn't
    # parse, so it stays as written.
    as_text = "You are pair, a helpful assistant who books tables."
    assert saved(destination)["system_prompt_excerpt"] == (
        written if "rb'" in written else as_text
    )


@pytest.mark.parametrize(
    "written, quote, refused",
    [
        # A word ending in a prefix letter keeps that letter, on both sides.
        pytest.param('PROMPT = "He said" " hello and goodbye."', 'He said hello and goodbye.', False, id="word-before-a-quote"),
        pytest.param('PROMPT = "Pick one of" "f the options."', "Pick one off the options.", False, id="prefix-letter-inside-a-string"),
    ],
)
def test_a_word_before_a_quote_is_not_a_prefix(tmp_path, root, written, quote, refused):
    (root / "prompt.py").write_text(written + "\n", encoding="utf-8")
    destination = tmp_path / "out"

    result = accept_contract(
        payload(
            hard_constraints=["Be polite."],
            system_prompt_excerpt=quote,
            system_prompt_from=[{"path": "prompt.py", "start_line": 1, "end_line": 1}],
        ),
        destination,
        source_root=root,
    )

    if refused:
        assert text_of(result) == REFUSED + not_the_quote("prompt.py 1-1")
    else:
        assert not result.get("is_error"), result


# A value inside a docstring or a multi-line string is not the model

_DOCSTRING = (
    "def build():\n"
    '    """Build the agent.\n'
    "\n"
    '    Example: model = "gpt-4o"\n'
    '    """\n'
    '    return Agent(model="claude-3-opus")\n'
)


@pytest.mark.parametrize(
    "file, written, line, name",
    [
        pytest.param("llm.py", _DOCSTRING, 4, "gpt-4o", id="docstring-line"),
        pytest.param("llm.py", "X = '''\nmodel = \"gpt-4o\"\n'''\n", 2, "gpt-4o", id="single-quote-block"),
        pytest.param("llm.py", 'PROMPT = """You are pair.\nUse "gpt-4o" for hard cases.\n"""\n', 2, "gpt-4o", id="prompt-line"),
        pytest.param("llm.py", 'PROMPT = """Use "gpt-4o" for hard cases."""\n', 1, "gpt-4o", id="opened-on-the-line"),
        pytest.param("llm.toml", 'notes = """\nmodel = "gpt-4o"\n"""\n', 2, "gpt-4o", id="toml-multiline"),
        pytest.param("llm.py", '"""Docs with \'\'\' inside.\nmodel = "gpt-4o"\n"""\n', 2, "gpt-4o", id="other-kind-does-not-close"),
        pytest.param("llm.py", 'X = """docs \'\'\' and "gpt-4o"\n"""\n', 1, "gpt-4o", id="other-kind-on-the-line-does-not-close"),
        pytest.param("llm.py", 'X = """gpt-4o" is the default"""\n', 1, "gpt-4o", id="a-block-that-opens-at-the-name"),
    ],
)
def test_a_value_inside_a_triple_quoted_block_is_not_the_model(root, file, written, line, name):
    (root / file).write_text(written, encoding="utf-8")

    problems, _, _ = checked(root, {"name": name, "path": file, "line": line})

    assert problems == [not_named(name, line, file)]


@pytest.mark.parametrize(
    "file, written, line, name",
    [
        pytest.param("llm.py", _DOCSTRING, 6, "claude-3-opus", id="closed-before"),
        pytest.param("llm.py", 'DOC = """notes"""; MODEL = "gpt-4o"\n', 1, "gpt-4o", id="closed-on-the-line"),
        pytest.param("llm.py", 'MODEL = """gpt-4o"""\n', 1, "gpt-4o", id="triple-quoted-value"),
        pytest.param("llm.py", "MODEL = '''gpt-4o'''\n", 1, "gpt-4o", id="triple-single-quoted-value"),
        pytest.param("llm.py", 'X = """a\nb"""\nMODEL = "gpt-4o"\n', 3, "gpt-4o", id="block-closed-on-an-earlier-line"),
    ],
)
def test_a_value_after_a_closed_block_is_the_model(root, file, written, line, name):
    (root / file).write_text(written, encoding="utf-8")

    problems, contract, _ = checked(root, {"name": name, "path": file, "line": line})

    assert problems == []
    assert contract.model is not None and contract.model.name == name


@pytest.mark.parametrize(
    "written",
    [
        pytest.param('"""' * (MIB // 3 - 20) + '\nMODEL = "gpt-4o"\n', id="a-file-of-triple-quotes"),
        pytest.param('"""' + '""" "gpt-4o" """' * (MIB // 20), id="a-line-of-blocks"),
    ],
)
def test_a_crafted_file_of_triple_quotes_does_not_hold_up_the_check(root, written):
    (root / "crafted.py").write_text(written, encoding="utf-8")
    line = written.count("\n") + (0 if written.endswith("\n") else 1)

    _, _, took = checked(root, {"name": "gpt-4o", "path": "crafted.py", "line": line})

    assert took < QUICK_SECONDS


def test_leaving_the_quote_out_is_not_asked_about(tmp_path, root):
    # Following the advice to leave the quote out must not set off the "no prompt" question.
    (root / "prompt.py").write_text('PROMPT = "You are pair."\n', encoding="utf-8")
    destination = tmp_path / "out"
    submit = submitter(destination, root)

    result = submit(
        payload(system_prompt_from=[{"path": "prompt.py", "start_line": 1, "end_line": 1}])
    )

    assert not result.get("is_error"), result
    assert saved(destination)["system_prompt_excerpt"] == "You are pair."


def test_a_prompt_path_through_a_link_outside_is_refused(tmp_path, root):
    (tmp_path / "outside.py").write_text('PROMPT = "elsewhere"\n', encoding="utf-8")
    link("../outside.py", root / "inside.py")

    result = accept_contract(
        payload(
            hard_constraints=["Be polite."],
            system_prompt_from=[{"path": "inside.py", "start_line": 1, "end_line": 1}],
        ),
        tmp_path / "out",
        source_root=root,
    )

    assert text_of(result) == (
        REFUSED + "system_prompt_from[0]: inside.py is not a file in the source"
    )


# What is looked up is not the model, however it is spelled


@pytest.mark.parametrize(
    "written, name",
    [
        # Keys shaped like model names, so the setting-shape rule passes them and the lookup is
        # what refuses them.
        pytest.param('MODEL = os.getenv("fast-4")', "fast-4", id="getenv-hyphenated"),
        pytest.param('MODEL = cfg.get("chat.v2")', "chat.v2", id="get-dotted"),
        pytest.param('MODEL = os.getenv("gpt_4o")', "gpt_4o", id="getenv-with-a-digit"),
        pytest.param('MODEL = os.environ["gpt-4o"]', "gpt-4o", id="subscript"),
        pytest.param('model = this.config.get<string>("gpt-4o");', "gpt-4o", id="get-generic"),
        pytest.param('model = configService.getOrThrow("gpt-4o");', "gpt-4o", id="get-or-throw"),
        pytest.param('model = props.getProperty("gpt-4o");', "gpt-4o", id="get-property"),
        pytest.param('MODEL = os.environ.get ("gpt-4o")', "gpt-4o", id="space-before-the-bracket"),
        pytest.param('MODEL = env.str("gpt-4o")', "gpt-4o", id="env-str"),
        pytest.param("$model = config('gpt-4o');", "gpt-4o", id="config-call"),
        pytest.param('model = env.getOrDefault("gpt-4o", x);', "gpt-4o", id="get-or-default"),
        pytest.param('model = bundle.getString("gpt-4o");', "gpt-4o", id="get-string"),
        pytest.param('model = config.getValue("gpt-4o");', "gpt-4o", id="get-value"),
        pytest.param("$model = env('gpt-4o');", "gpt-4o", id="env-call"),
    ],
)
def test_a_lookup_key_is_not_the_model(root, written, name):
    (root / "llm.py").write_text(f"import os\n{written}\n", encoding="utf-8")

    problems, _, _ = checked(root, {"name": name, "path": "llm.py", "line": 2})

    assert problems == [not_named(name, 2, "llm.py")]


@pytest.mark.parametrize(
    "written, name",
    [
        pytest.param('MODELS = ["gpt-4o", "gpt-4o-mini"]', "gpt-4o", id="list-literal"),
        pytest.param('model = genai.GenerativeModel("gemini-1.5-pro")', "gemini-1.5-pro", id="constructor"),
        pytest.param('llm = target("gpt-4o")', "gpt-4o", id="a-call-ending-in-get"),
        pytest.param('llm = my_get("gpt-4o")', "gpt-4o", id="a-call-ending-in-_get"),
        pytest.param('["gpt-4o", "gpt-4o-mini"]', "gpt-4o", id="a-list-at-the-line-start"),
    ],
)
def test_a_value_passed_to_a_call_is_the_model(root, written, name):
    (root / "llm.py").write_text(f"import os\n{written}\n", encoding="utf-8")

    problems, contract, _ = checked(root, {"name": name, "path": "llm.py", "line": 2})

    assert problems == []
    assert contract.model is not None and contract.model.name == name


@pytest.mark.parametrize(
    "file, written, name",
    [
        pytest.param("llm.ts", 'const model = "gpt-4o"; /* was "gpt-4o-mini" */', "gpt-4o-mini", id="block-comment"),
        pytest.param("llm.html", '<!-- model: "gpt-4o-mini" -->', "gpt-4o-mini", id="markup-comment"),
        pytest.param("llm.html", 'x <!-- "gpt-4o-mini" -->', "gpt-4o-mini", id="trailing-markup-comment"),
    ],
)
def test_a_value_in_a_block_comment_is_not_the_model(root, file, written, name):
    (root / file).write_text(f"# settings\n{written}\n", encoding="utf-8")

    problems, _, _ = checked(root, {"name": name, "path": file, "line": 2})

    assert problems == [not_named(name, 2, file)]


@pytest.mark.parametrize(
    "file, written, line",
    [
        pytest.param("a.js", '/*\nmodel: "gpt-4o"\n*/\n', 2, id="a-block-over-lines"),
        pytest.param(
            "a.js",
            'const a = 1; /* was\nnotes\nconst model = "gpt-4o";\n*/\n',
            3,
            id="opened-after-code",
        ),
        pytest.param(
            "a.js", '/* was\nconst model = "gpt-4o"; */\n', 2, id="before-the-closer"
        ),
        pytest.param(
            "a.ts",
            '/** Settings.\n  @default "gpt-4o"\n */\n',
            2,
            id="a-doc-comment-without-stars",
        ),
        pytest.param(
            "page.html",
            '<!--\nmodel: "gpt-4o"\n-->\n',
            2,
            id="a-markup-block-over-lines",
        ),
        pytest.param(
            "page.xml",
            '<!-- was\n<model>"gpt-4o"</model> -->\n',
            2,
            id="a-markup-block-before-its-closer",
        ),
        pytest.param(
            "page.vue",
            '<template>\n<!--\n<x model="gpt-4o"/>\n-->\n</template>\n',
            3,
            id="a-markup-block-in-a-component",
        ),
        pytest.param(
            "a.js",
            '/* was\nconst model = "gpt-4o";\nmore\n*/\n',
            2,
            id="a-closer-after-the-cited-line",
        ),
        pytest.param(
            "a.js",
            '/* a */\nx\n/* real\nconst model = "gpt-4o";\n*/\n',
            4,
            id="a-comment-after-an-earlier-closed-one",
        ),
        # <!-- runs on over lines in every file but code and configuration: XML under any
        # suffix, and templates that mix markup with code.
        pytest.param(
            "App.config",
            '<!--\n<add key="model" value="gpt-4o"/>\n-->\n',
            2,
            id="a-markup-block-in-dotnet-config",
        ),
        pytest.param(
            "a.csproj",
            '<!-- was\n<Model>"gpt-4o"</Model>\n-->\n',
            2,
            id="a-markup-block-in-a-project-file",
        ),
        pytest.param(
            "page.php",
            '<!--\n<?php $model = "gpt-4o"; ?>\n-->\n',
            2,
            id="a-markup-block-in-php",
        ),
        pytest.param(
            "env.xml",
            '<!--\n<model>"gpt-4o"</model>\n-->\n',
            2,
            id="a-markup-block-in-markup-named-like-configuration",
        ),
    ],
)
def test_a_value_inside_a_block_comment_over_lines_is_not_the_model(
    root, file, written, line
):
    (root / file).write_text(written, encoding="utf-8")

    problems, _, _ = checked(root, {"name": "gpt-4o", "path": file, "line": line})

    assert problems == [not_named("gpt-4o", line, file)]


@pytest.mark.parametrize(
    "file, written, line",
    [
        pytest.param(
            "a.js",
            '/*\nold\n*/\nconst model = "gpt-4o";\n',
            4,
            id="after-the-closing-line",
        ),
        pytest.param(
            "a.js",
            '/*\nold */ const model = "gpt-4o";\n',
            2,
            id="after-the-closer-on-its-line",
        ),
        pytest.param(
            "a.js",
            '/* old */\nconst model = "gpt-4o";\n',
            2,
            id="closed-on-an-earlier-line",
        ),
        pytest.param(
            "a.js",
            '/* old */ const model = "gpt-4o";\n',
            1,
            id="closed-on-the-same-line",
        ),
        pytest.param(
            "page.html",
            '<!--\nold\n-->\n<script>const model = "gpt-4o";</script>\n',
            4,
            id="after-a-markup-block",
        ),
        pytest.param(
            "a.js",
            'const open = "/*";\nconst model = "gpt-4o";\n',
            2,
            id="an-opener-in-a-string",
        ),
        pytest.param(
            "a.js",
            "const open = '<!--';\nconst model = \"gpt-4o\";\n",
            2,
            id="a-markup-opener-in-a-string",
        ),
        pytest.param(
            "a.js",
            'const s = `/*\n`;\nconst model = "gpt-4o";\n',
            3,
            id="an-opener-in-a-template",
        ),
        pytest.param(
            "a.js",
            '// see /* and <!--\nconst model = "gpt-4o";\n',
            2,
            id="openers-in-a-line-comment",
        ),
        pytest.param(
            "a.ts", 'const files = data/*\nconst model = "gpt-4o";\n', 2, id="a-glob"
        ),
        pytest.param(
            "Dockerfile",
            "COPY data/* /app/\nENV MODEL=gpt-4o\n",
            2,
            id="a-glob-in-configuration",
        ),
        pytest.param(
            "llm.py", '# see /* below\nMODEL = "gpt-4o"\n', 2, id="python-hash-comment"
        ),
        pytest.param(
            "llm.py",
            'X = a /*b\nMODEL = "gpt-4o"\n',
            2,
            id="python-has-no-block-comments",
        ),
        pytest.param(
            "llm.py",
            '# <!-- a note\nMODEL = "gpt-4o"\n',
            2,
            id="python-hash-comment-markup",
        ),
        pytest.param(
            "llm.yaml",
            "# <!-- a note\nmodel: gpt-4o\n",
            2,
            id="yaml-hash-comment-markup",
        ),
        pytest.param(
            "q.sql",
            "-- see /* below\nSET model = 'gpt-4o';\n",
            2,
            id="sql-dash-comment",
        ),
        pytest.param(
            "llm.ini", "; <!-- a note\nmodel = gpt-4o\n", 2, id="ini-semicolon-comment"
        ),
        pytest.param(
            "a.kt",
            '"""\n/*\n"""\nval model = "gpt-4o"\n',
            4,
            id="an-opener-inside-a-triple-quote",
        ),
        pytest.param(
            "a.kt",
            '/*\n"""\n*/\nval model = "gpt-4o"\n',
            4,
            id="a-triple-quote-inside-a-comment",
        ),
        # An opener whose closer is on no later line is text, not a comment over the rest of
        # the file. And <!-- runs on over lines only outside code and configuration.
        pytest.param(
            "a.js",
            'const isComment = /<!--/.test(s);\nconst model = "gpt-4o";\n',
            2,
            id="a-markup-opener-in-a-regex",
        ),
        pytest.param(
            "a.js",
            'const re = /\\/*/g;\nconst model = "gpt-4o";\n',
            2,
            id="a-block-opener-in-a-regex",
        ),
        pytest.param(
            "c.yaml", "banner: <!-- top\nmodel: gpt-4o\n", 2, id="a-markup-opener-in-yaml"
        ),
        pytest.param(".env", "BANNER=<!--\nMODEL=gpt-4o\n", 2, id="a-markup-opener-in-env"),
        pytest.param(
            "a.sh",
            'cat <<EOF\n<!-- header\nEOF\nMODEL="gpt-4o"\n',
            4,
            id="a-markup-opener-in-a-heredoc",
        ),
        pytest.param(
            "a.ts",
            'const t = `\n/* todo\n`;\nconst model = "gpt-4o";\n',
            4,
            id="a-block-opener-in-a-template",
        ),
        pytest.param(
            "a.js",
            'const a = /<!--/;\nconst model = "gpt-4o";\nconst b = /-->/;\n',
            2,
            id="a-markup-opener-outside-markup-with-a-closer-later",
        ),
        pytest.param(
            "c.yaml",
            "banner: <!-- top\nmodel: gpt-4o\nfooter: -->\n",
            2,
            id="a-markup-opener-in-configuration-with-a-closer-later",
        ),
        pytest.param(
            ".env",
            "BANNER=<!--\nMODEL=gpt-4o\nFOOTER=-->\n",
            2,
            id="a-markup-opener-in-configuration-by-name-with-a-closer-later",
        ),
    ],
)
def test_a_value_outside_a_block_comment_is_the_model(root, file, written, line):
    (root / file).write_text(written, encoding="utf-8")

    problems, contract, _ = checked(
        root, {"name": "gpt-4o", "path": file, "line": line}
    )

    assert problems == []
    assert contract.model is not None and contract.model.name == "gpt-4o"


@pytest.mark.parametrize(
    "written",
    [
        pytest.param(
            "/*\n" * (MIB // 12 - 20) + 'const model = "gpt-4o";\n',
            id="a-file-of-openers",
        ),
        pytest.param(
            "*/ /*\n" * (MIB // 24 - 20) + 'const model = "gpt-4o";\n',
            id="a-file-of-closers-and-openers",
        ),
        pytest.param(
            "<!--\n" * (MIB // 20 - 20) + 'const model = "gpt-4o";\n',
            id="a-file-of-markup-openers",
        ),
    ],
)
def test_a_crafted_file_of_block_comments_does_not_hold_up_the_check(root, written):
    (root / "crafted.js").write_text(written, encoding="utf-8")
    line = written.count("\n")

    _, _, took = checked(root, {"name": "gpt-4o", "path": "crafted.js", "line": line})

    assert took < BLOCK_SCAN_SECONDS


def test_a_line_of_closed_blocks_takes_time_in_step_with_its_length(root):
    # At a size a slow runner can afford, a bound on the time alone can't tell a scan that copies
    # the rest of the line for each closer from one that doesn't (0.10 s against 0.05 s): how the
    # time grows does. Four times the line takes about four times as long, a quadratic scan about
    # sixteen. The runs alternate, and the fastest of each is kept, so load reaches both alike.
    def took(blocks: int) -> float:
        (root / "crafted.js").write_text("/* */ " * blocks + '"gpt-4o"\n', encoding="utf-8")
        return checked(root, {"name": "gpt-4o", "path": "crafted.js", "line": 1})[2]

    short: list[float] = []
    long: list[float] = []
    for _ in range(3):
        short.append(took(MIB // 24 - 20))
        long.append(took(MIB // 6 - 20))

    assert min(long) < BLOCK_SCAN_SECONDS
    assert min(long) < 8 * min(short)


def test_lines_inside_a_block_comment_without_its_closer_are_not_scanned(
    root, monkeypatch
):
    from fi.alk.harness import model_citation

    written = "/*\n" + "x\n" * 499 + "*/\n" + "y\n" * 499 + 'const model = "gpt-4o";\n'
    (root / "a.js").write_text(written, encoding="utf-8")
    scanned: list[str] = []
    real_scan = model_citation._line_scan
    monkeypatch.setattr(
        model_citation,
        "_line_scan",
        lambda line, *a, **k: scanned.append(line) or real_scan(line, *a, **k),
    )

    problems, _, _ = checked(root, {"name": "gpt-4o", "path": "a.js", "line": 1001})

    assert problems == []
    # The block's opening and closing lines, and the cited line: nothing between.
    assert scanned == ["/*", "*/", 'const model = "gpt-4o";']


def test_a_prompt_with_escaped_characters_holds_the_quote(tmp_path, root):
    # json.dump writes every non-ASCII character as an escape; the quote has the character.
    written = '{"prompt": "You are pair \\u2014 a helpful assistant who books tables."}'
    (root / "prompt.json").write_text(written + "\n", encoding="utf-8")
    destination = tmp_path / "out"

    result = accept_contract(
        payload(
            hard_constraints=["Be polite."],
            system_prompt_excerpt="You are pair — a helpful assistant who books tables.",
            system_prompt_from=[{"path": "prompt.json", "start_line": 1, "end_line": 1}],
        ),
        destination,
        source_root=root,
    )

    assert not result.get("is_error"), result
    assert saved(destination)["system_prompt_excerpt"] == written


# Code between the string pieces of a prompt is passed over, a little at a time

_LONG_OPENING = (
    "You are Acme's booking agent. Help guests book tables, change bookings and cancel them. "
)


@pytest.mark.parametrize(
    "written, quote",
    [
        pytest.param(
            f'PROMPT = (\n    "{_LONG_OPENING}"\n    f"Today is {{today}}. "\n    "Be warm and brief."\n)',
            _LONG_OPENING + "Today is {today}. Be warm and brief.",
            id="f-string-piece-late",
        ),
        pytest.param(
            f'PROMPT = (\n    "{_LONG_OPENING}"  # the rules\n    "Be warm and brief."\n)',
            _LONG_OPENING + "Be warm and brief.",
            id="comment-between-pieces",
        ),
        pytest.param(
            f'PROMPT = (\n    "{_LONG_OPENING}"\n    r"Never share \\d+ ids. "\n    "Be warm and brief."\n)',
            _LONG_OPENING + "Never share \\d+ ids. Be warm and brief.",
            id="raw-piece-late",
        ),
        pytest.param(
            f'PROMPT = "{_LONG_OPENING}" + NAME + " Be warm and brief."',
            _LONG_OPENING + "Be warm and brief.",
            id="a-variable-left-out",
        ),
        pytest.param(
            f'PROMPT = "{_LONG_OPENING}<rules>Be warm and brief.</rules>"',
            _LONG_OPENING + "Be warm and brief.",
            id="markup-left-out",
        ),
        pytest.param(
            f'PROMPT = "{_LONG_OPENING}{{{{ guest_name }}}}, be warm and brief."',
            _LONG_OPENING + "Be warm and brief.",
            id="a-placeholder-left-out",
        ),
    ],
)
def test_code_between_string_pieces_is_passed_over(
    request, tmp_path, root, written, quote
):
    (root / "prompt.py").write_text(written + "\n", encoding="utf-8")
    count = len(written.splitlines())
    destination = tmp_path / "out"

    result = accept_contract(
        payload(
            hard_constraints=["Be polite."],
            system_prompt_excerpt=quote,
            system_prompt_from=[{"path": "prompt.py", "start_line": 1, "end_line": count}],
        ),
        destination,
        source_root=root,
    )

    assert not result.get("is_error"), result
    # A prompt only known when the agent runs stays as written; one plain string is its text.
    plain = {
        "comment-between-pieces": _LONG_OPENING + "Be warm and brief.",
        "raw-piece-late": _LONG_OPENING + "Never share \\d+ ids. Be warm and brief.",
        "markup-left-out": _LONG_OPENING + "<rules>Be warm and brief.</rules>",
        "a-placeholder-left-out": _LONG_OPENING
        + "{{ guest_name }}, be warm and brief.",
    }
    kept = plain.get(request.node.callspec.id, written)
    assert saved(destination)["system_prompt_excerpt"] == kept


def test_a_long_gap_between_words_is_not_passed_over(tmp_path, root):
    written = (
        f'PROMPT = (\n    "{_LONG_OPENING}"  # twenty-five letters of a comment here\n'
        '    "Be warm and brief."\n)'
    )
    (root / "prompt.py").write_text(written + "\n", encoding="utf-8")

    result = accept_contract(
        payload(
            hard_constraints=["Be polite."],
            system_prompt_excerpt=_LONG_OPENING + "Be warm and brief.",
            system_prompt_from=[{"path": "prompt.py", "start_line": 1, "end_line": 4}],
        ),
        tmp_path / "out",
        source_root=root,
    )

    assert text_of(result) == REFUSED + not_the_quote("prompt.py 1-4")


def test_a_quote_that_passed_replaces_the_held_one(tmp_path, root):
    (root / "agent.py").write_text(_BOOKING, encoding="utf-8")
    destination = tmp_path / "out"
    submit = submitter(destination, root)
    prompt = [{"path": "agent.py", "start_line": 6, "end_line": 12}]

    first = submit(
        payload(
            hard_constraints=["Be polite."],
            system_prompt_excerpt="You are pair, a helpful assistant.",
            system_prompt_from=[{"path": "agent.py", "start_line": 1, "end_line": 4}],
        )
    )
    assert first.get("is_error"), first
    second = submit(
        payload(
            hard_constraints=["Be polite."],
            system_prompt_excerpt=_BOOKING_QUOTE,
            system_prompt_from=prompt,
        )
    )
    assert not second.get("is_error"), second

    # The lines again, without a quote: checked against the quote that passed, not the old one.
    third = submit(payload(hard_constraints=["Be polite."], system_prompt_from=prompt))

    assert not third.get("is_error"), third
    assert saved(destination)["system_prompt_excerpt"] == _BOOKING_QUOTE
    assert saved(destination)["system_prompt_from"] == prompt


@pytest.mark.parametrize("placeholder", ["...", "…", "[...]", "-", "—", "?"])
def test_a_quote_without_words_does_not_skip_the_held_one(tmp_path, root, placeholder):
    (root / "agent.py").write_text(_BOOKING, encoding="utf-8")
    destination = tmp_path / "out"
    submit = submitter(destination, root)
    imports = [{"path": "agent.py", "start_line": 1, "end_line": 4}]

    first = submit(
        payload(
            hard_constraints=["Be polite."],
            system_prompt_excerpt=_BOOKING_QUOTE,
            system_prompt_from=imports,
        )
    )
    assert first.get("is_error"), first

    again = payload(
        hard_constraints=["Be polite."], system_prompt_excerpt=placeholder, system_prompt_from=imports
    )
    second = submit(again)
    assert text_of(second) == REFUSED + lines_alone("agent.py 1-4", _BOOKING_QUOTE)

    third = submit(again)
    assert not third.get("is_error"), third
    assert saved(destination)["system_prompt_excerpt"] == _BOOKING_QUOTE
    assert saved(destination)["system_prompt_from"] == []
    assert saved(destination)["unconfirmed_prompt_from"] == imports


@pytest.mark.parametrize(
    "written",
    [
        pytest.param('PROMPT = "Order a caf\\u00e9 here, then wait for the bill."', id="short-unicode-escape"),
        pytest.param('PROMPT = "Order a caf\\xe9 here, then wait for the bill."', id="hex-escape"),
        pytest.param('PROMPT = "Order a caf\\U000000e9 here, then wait for the bill."', id="long-unicode-escape"),
        pytest.param('PROMPT = "Order a caf\\N{LATIN SMALL LETTER E WITH ACUTE} here, then wait for the bill."', id="named-escape"),
        pytest.param('PROMPT = "Order a caf\\351 here, then wait for the bill."', id="octal-escape"),
    ],
)
def test_more_escapes_hold_the_quote(tmp_path, root, written):
    (root / "prompt.py").write_text(written + "\n", encoding="utf-8")
    destination = tmp_path / "out"

    result = accept_contract(
        payload(
            hard_constraints=["Be polite."],
            system_prompt_excerpt="Order a café here, then wait for the bill.",
            system_prompt_from=[{"path": "prompt.py", "start_line": 1, "end_line": 1}],
        ),
        destination,
        source_root=root,
    )

    assert not result.get("is_error"), result


def test_a_quote_that_grows_when_normalised_costs_little(root):
    from fi.alk.harness.model_citation import quote_problem

    import tracemalloc

    # U+FDFA grows eighteen times under NFKC; NFC leaves it as it is.
    copied = "\ufdfa" * (MIB // 3)
    tracemalloc.start()
    try:
        started = time.perf_counter()
        quote_problem("\ufdfa" * 1000 + " b", copied, "agent.py 1-1")
        took = time.perf_counter() - started
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert took < QUICK_SECONDS_TRACED
    assert peak < 32 * MIB


# An apostrophe in bare text doesn't hide the comment after it


@pytest.mark.parametrize(
    "file, written, name",
    [
        pytest.param("cfg.yaml", "description: Pair's booking agent  # model: gpt-4o-mini", "gpt-4o-mini", id="yaml"),
        pytest.param(".env", "AGENT_NAME=Bob's agent # MODEL=gpt-4o-mini", "gpt-4o-mini", id="env"),
        pytest.param("llm.sh", "echo it\\'s # 'gpt-4o-mini'", "gpt-4o-mini", id="shell-escaped"),
        pytest.param("lib.rs", "fn f<'a>(x: &'a str) -> &'a str { x } // \"gpt-4o-mini\"", "gpt-4o-mini", id="rust-lifetimes"),
        pytest.param("cfg.yaml", "note: Pair's agent # it's \"gpt-4o-mini\"", "gpt-4o-mini", id="apostrophes-around-the-marker"),
        pytest.param("llm.ini", "; model = gpt-4o-mini", "gpt-4o-mini", id="ini-comment"),
    ],
)
def test_an_apostrophe_does_not_hide_a_comment(root, file, written, name):
    (root / file).write_text(f"# settings\n{written}\n", encoding="utf-8")

    problems, _, _ = checked(root, {"name": name, "path": file, "line": 2})

    # In a .env file a line whose setting isn't a model's is refused before it is read (TH-9042).
    assert problems == [not_a_model_line(file, 2) if file == ".env" else not_named(name, 2, file)]


@pytest.mark.parametrize(
    "file, written, name",
    [
        pytest.param("run.sh", "curl -s http://localhost:8000/v1/chat/completions -d '{\"model\": \"gpt-4o\"}'", "gpt-4o", id="curl"),
        pytest.param("run.sh", "python app.py --base-url=http://localhost:4000 --model=gpt-4o", "gpt-4o", id="url-flag"),
        pytest.param("Dockerfile", "CMD python app.py --base-url=http://ollama:11434 --model=llama3", "llama3", id="dockerfile-cmd"),
        pytest.param("cfg.yaml", "llm: {base_url: http://localhost:11434, model: llama3}", "llama3", id="yaml-flow-map"),
        pytest.param("run.sh", 'exec uv run -- python -m app --model "gpt-4o"', "gpt-4o", id="uv-run"),
        pytest.param("Dockerfile", "CMD tini -- python app.py --model=gpt-4o", "gpt-4o", id="tini"),
        pytest.param("run.sh", "for f in data/*; do MODEL=gpt-4o; done", "gpt-4o", id="glob"),
        pytest.param("run.sh", "[ ${#MODELS[@]} -eq 0 ] && MODEL=gpt-4o", "gpt-4o", id="shell-length"),
        pytest.param("llm.py", "n = len(x)//2; model = 'gpt-4o'", "gpt-4o", id="floor-division"),
        pytest.param("llm.ts", ' */ const model = "gpt-4o";', "gpt-4o", id="after-a-block-comment-closes"),
    ],
)
def test_urls_globs_and_dashes_are_not_comments(root, file, written, name):
    (root / file).write_text(f"# settings\n{written}\n", encoding="utf-8")

    problems, contract, _ = checked(root, {"name": name, "path": file, "line": 2})

    assert problems == []
    assert contract.model is not None and contract.model.name == name


@pytest.mark.parametrize(
    "written, name",
    [
        pytest.param('DEPLOYMENT = "gpt-4o_deployment"', "gpt-4o_deployment", id="underscore-deployment"),
        pytest.param('DEPLOYMENT = "chat-deployment"', "chat-deployment", id="deployment-without-a-digit"),
        pytest.param('MODEL = "azure/gpt4o_deployment"', "azure/gpt4o_deployment", id="provider-prefixed-deployment"),
        # A setting's word with a version and no underscore: a deployment's own name.
        pytest.param('DEPLOYMENT = "gpt4o-default"', "gpt4o-default", id="versioned-with-a-setting-word"),
    ],
)
def test_deployment_ids_are_models(root, written, name):
    (root / "llm.py").write_text(f"# the model\n{written}\n", encoding="utf-8")

    problems, contract, _ = checked(root, {"name": name, "path": "llm.py", "line": 2})

    assert problems == []
    assert contract.model is not None and contract.model.name == name


def test_a_crafted_line_of_generic_calls_does_not_hold_up_the_check(root):
    # Each occurrence looks back for a generic's < only a few characters, not to the first get<.
    (root / "crafted.ts").write_text('get<x>("a") ' + '>("a") ' * 100_000, encoding="utf-8")

    _, _, took = checked(root, {"name": "a", "path": "crafted.ts", "line": 1})

    assert took < QUICK_SECONDS


def test_a_crafted_line_of_apostrophes_does_not_hold_up_the_check(root):
    # Once one apostrophe finds no partner, none after it is paired again.
    # Small enough that pairing each apostrophe again would show as seconds, not hang.
    (root / "crafted.py").write_text("'" + "\\'" * 40_000 + "\n", encoding="utf-8")

    problems, _, took = checked(root, {"name": "a", "path": "crafted.py", "line": 1})

    assert problems == [not_named("a", 1, "crafted.py")]
    assert took < QUICK_SECONDS


# Lines sent alone after a refusal are asked about once more before either side is given up


def test_right_lines_sent_alone_after_a_refused_paraphrase_are_kept(tmp_path, root):
    (root / "agent.py").write_text(_BOOKING, encoding="utf-8")
    destination = tmp_path / "out"
    submit = submitter(destination, root)
    prompt = [{"path": "agent.py", "start_line": 6, "end_line": 12}]
    paraphrase = "Acme booking agent: helps guests reserve tables and never shares bookings."

    first = submit(
        payload(hard_constraints=["Be polite."], system_prompt_excerpt=paraphrase, system_prompt_from=prompt)
    )
    assert text_of(first).startswith(REFUSED + not_the_quote("agent.py 6-12"))
    second = submit(payload(hard_constraints=["Be polite."], system_prompt_from=prompt))
    assert text_of(second) == REFUSED + lines_alone("agent.py 6-12", paraphrase)

    # Quoted word for word from the lines, as asked: the lines are copied, nothing unconfirmed.
    third = submit(
        payload(hard_constraints=["Be polite."], system_prompt_excerpt=_BOOKING_QUOTE, system_prompt_from=prompt)
    )

    assert not third.get("is_error"), third
    contract = saved(destination)
    assert contract["system_prompt_excerpt"] == _BOOKING_QUOTE
    assert contract["system_prompt_from"] == prompt
    assert "unconfirmed_prompt_from" not in contract


def test_unconfirmed_lines_reach_the_document(tmp_path, root):
    from fi.alk.providers.agent import build_authored_agent

    (root / "agent.py").write_text(_BOOKING, encoding="utf-8")
    destination = tmp_path / "out"
    submit = submitter(destination, root)
    imports = [{"path": "agent.py", "start_line": 1, "end_line": 4}]
    quoted = payload(hard_constraints=["Be polite."], system_prompt_excerpt=_BOOKING_QUOTE, system_prompt_from=imports)

    assert submit(quoted).get("is_error")
    assert submit(payload(hard_constraints=["Be polite."], system_prompt_from=imports)).get("is_error")
    assert not submit(payload(hard_constraints=["Be polite."], system_prompt_from=imports)).get("is_error")

    contract = AgentContract.model_validate(saved(destination)).model_dump(mode="json")
    document = build_authored_agent(contract)
    assert document["behaviour"][0]["instructions"] == _BOOKING_QUOTE
    assert document["extension"]["contract"]["unconfirmed_prompt_from"] == imports


def test_only_the_save_records_unconfirmed_lines(tmp_path, root):
    destination = tmp_path / "out"
    claimed = [{"path": "agent.py", "start_line": 1, "end_line": 1}]

    result = accept_contract(
        payload(hard_constraints=["Be polite."], unconfirmed_prompt_from=claimed),
        destination,
        source_root=root,
    )

    assert not result.get("is_error"), result
    assert "unconfirmed_prompt_from" not in saved(destination)


def test_a_quote_whose_start_matches_everywhere_does_not_hold_up_the_check(root):
    from fi.alk.harness.model_citation import quote_problem

    # Every start matches a thousand words before failing: the attempts are counted and stop.
    started = time.perf_counter()
    answer = quote_problem("a " * 1000 + "b", "a" * MIB, "agent.py 1-1")
    took = time.perf_counter() - started

    assert answer is not None
    assert took < QUICK_SECONDS


def test_a_first_word_found_early_is_tried_again(tmp_path, root):
    # "you" first appears in the comment, too far from "are"; the prompt's own "You are" follows.
    written = "# you should keep this comment long enough to break the match\n" + _BOOKING
    (root / "agent.py").write_text(written, encoding="utf-8")
    destination = tmp_path / "out"

    result = accept_contract(
        payload(
            hard_constraints=["Be polite."],
            system_prompt_excerpt=_BOOKING_QUOTE,
            system_prompt_from=[{"path": "agent.py", "start_line": 1, "end_line": 13}],
        ),
        destination,
        source_root=root,
    )

    assert not result.get("is_error"), result
    assert saved(destination)["system_prompt_excerpt"] == "\n".join(written.splitlines())


def test_wrong_lines_alone_after_a_passed_quote_are_asked_about_then_left_out(tmp_path, root):
    (root / "agent.py").write_text(_BOOKING, encoding="utf-8")
    destination = tmp_path / "out"
    submit = submitter(destination, root)
    imports = [{"path": "agent.py", "start_line": 1, "end_line": 4}]

    first = submit(
        payload(
            hard_constraints=["Be polite."],
            system_prompt_excerpt=_BOOKING_QUOTE,
            system_prompt_from=[{"path": "agent.py", "start_line": 6, "end_line": 12}],
        )
    )
    assert not first.get("is_error"), first
    second = submit(payload(hard_constraints=["Be polite."], system_prompt_from=imports))
    assert text_of(second) == REFUSED + lines_alone("agent.py 1-4", _BOOKING_QUOTE)

    third = submit(payload(hard_constraints=["Be polite."], system_prompt_from=imports))

    assert not third.get("is_error"), third
    assert saved(destination)["system_prompt_excerpt"] == _BOOKING_QUOTE
    assert saved(destination)["unconfirmed_prompt_from"] == imports


# A quote is held from the moment it is sent, whatever sends the call back


@pytest.mark.parametrize(
    "first",
    [
        pytest.param({}, id="asked-for-lines"),
        pytest.param({"modality": "telepathy"}, id="refused-before-the-checks"),
    ],
)
def test_a_quote_sent_without_lines_is_held(tmp_path, root, first):
    (root / "agent.py").write_text(_BOOKING, encoding="utf-8")
    destination = tmp_path / "out"
    submit = submitter(destination, root)
    imports = [{"path": "agent.py", "start_line": 1, "end_line": 4}]

    sent_back = submit(
        payload(hard_constraints=["Be polite."], system_prompt_excerpt=_BOOKING_QUOTE, **first)
    )
    assert sent_back.get("is_error"), sent_back

    second = submit(payload(hard_constraints=["Be polite."], system_prompt_from=imports))
    assert text_of(second) == REFUSED + lines_alone("agent.py 1-4", _BOOKING_QUOTE)
    third = submit(payload(hard_constraints=["Be polite."], system_prompt_from=imports))

    assert not third.get("is_error"), third
    assert saved(destination)["system_prompt_excerpt"] == _BOOKING_QUOTE
    assert saved(destination)["unconfirmed_prompt_from"] == imports


def test_the_quote_shown_with_lines_sent_alone_is_on_one_line(tmp_path, root):
    (root / "agent.py").write_text(_BOOKING, encoding="utf-8")
    submit = submitter(tmp_path / "out", root)
    imports = [{"path": "agent.py", "start_line": 1, "end_line": 4}]
    quote = "You are Acme's booking agent.\n\nHelp guests book tables."

    submit(payload(hard_constraints=["Be polite."], system_prompt_excerpt=quote, system_prompt_from=imports))
    second = submit(payload(hard_constraints=["Be polite."], system_prompt_from=imports))

    assert "(You are Acme's booking agent. Help guests book tables.)" in text_of(second)


@pytest.mark.parametrize("placeholder", ["n/a", "N/A", "TBD", "none", "see lines", "as above"])
def test_a_quote_of_a_few_letters_says_nothing(tmp_path, root, placeholder):
    (root / "agent.py").write_text(_BOOKING, encoding="utf-8")
    destination = tmp_path / "out"
    submit = submitter(destination, root)
    imports = [{"path": "agent.py", "start_line": 1, "end_line": 4}]

    assert submit(
        payload(hard_constraints=["Be polite."], system_prompt_excerpt=_BOOKING_QUOTE, system_prompt_from=imports)
    ).get("is_error")
    again = payload(hard_constraints=["Be polite."], system_prompt_excerpt=placeholder, system_prompt_from=imports)

    assert text_of(submit(again)) == REFUSED + lines_alone("agent.py 1-4", _BOOKING_QUOTE)
    assert not submit(again).get("is_error")
    assert saved(destination)["system_prompt_excerpt"] == _BOOKING_QUOTE
    assert saved(destination)["unconfirmed_prompt_from"] == imports


# The gap between two words of a quote is 24 letters, no more


@pytest.mark.parametrize("letters, refused", [(24, False), (25, True)])
def test_the_gap_between_words_is_24_letters(letters, refused):
    from fi.alk.harness.model_citation import quote_problem

    copied = "Confirm every booking " + "x" * letters + " before saving it."

    answer = quote_problem("Confirm every booking before saving it.", copied, "agent.py 1-1")

    assert (answer is not None) is refused


# Each search is charged what it reads


def test_an_elided_quote_of_a_long_prompt_holds(tmp_path, root):
    from fi.alk.harness.model_citation import quote_problem

    filler = "A guest asks a question and a host answers it at a table. " * 3_000
    copied = f'PROMPT = """You are Acme\'s booking agent. {filler}A short answer is best."""'

    answer = quote_problem(
        "You are Acme's booking agent. ... A short answer is best.", copied, "agent.py 1-1"
    )

    assert answer is None


def test_a_crafted_long_word_costs_little():
    from fi.alk.harness.model_citation import _holds, _letters, quote_pieces

    # Each false start at the first word is charged the second word it failed on: without that
    # charge the search makes a try at every one of a million places. Counted by the searches made,
    # not by seconds, which a loaded runner moves more than the missing charge does.
    class Counting(str):
        searches = 0

        def find(self, *args):
            Counting.searches += 1
            return super().find(*args)

    pieces = quote_pieces("a " + "a" * MIB + "b")

    held = _holds(Counting(_letters("a" * MIB)), pieces)

    assert held is False
    assert Counting.searches < 1_000


# Scripts written without spaces: each character is a word


@pytest.mark.parametrize(
    "written, quote",
    [
        pytest.param('PROMPT = ("你是一个乐于助人的订餐" f"助手，今天是{today}。")', "你是一个乐于助人的订餐助手，今天是{today}。", id="chinese-prefix-mid-clause"),
        pytest.param('PROMPT = ("你是一个乐于助人的订餐"  # 角色\n    "助手，请礼貌地回答。")', "你是一个乐于助人的订餐助手，请礼貌地回答。", id="chinese-comment-mid-clause"),
        pytest.param('PROMPT = ("あなたは親切な予約" f"アシスタントです。{name}")', "あなたは親切な予約アシスタントです。", id="japanese-prefix-mid-clause"),
        pytest.param('PROMPT = "あなたは予約・案内のアシスタントです。"', "あなたは予約・案内のアシスタントです。", id="japanese-middle-dot"),
        pytest.param('PROMPT = ("คุณเป็นผู้ช่วย" f"จองโต๊ะที่สุภาพ")', "คุณเป็นผู้ช่วยจองโต๊ะที่สุภาพ", id="thai"),
        pytest.param('PROMPT = "သင်သည် စားပွဲ ကြိုတင်မှာယူမှု အကူအညီပေးသူ ဖြစ်သည်။"', "သင်သည် စားပွဲ ကြိုတင်မှာယူမှု အကူအညီပေးသူ ဖြစ်သည်။", id="burmese"),
        pytest.param('PROMPT = "អ្នកគឺជាជំនួយការកក់តុដែលគួរសម។"', "អ្នកគឺជាជំនួយការកក់តុដែលគួរសម។", id="khmer"),
    ],
)
def test_an_unspaced_prompt_holds_its_quote(tmp_path, root, written, quote):
    (root / "prompt.py").write_text(written + "\n", encoding="utf-8")
    count = len(written.splitlines())
    destination = tmp_path / "out"

    result = accept_contract(
        payload(
            hard_constraints=["Be polite."],
            system_prompt_excerpt=quote,
            system_prompt_from=[{"path": "prompt.py", "start_line": 1, "end_line": count}],
        ),
        destination,
        source_root=root,
    )

    assert not result.get("is_error"), result


def test_an_escape_that_names_no_character_is_kept_as_written(tmp_path, root):
    from fi.alk.harness.model_citation import quote_problem

    quote = "Order a table \\UFFFFFFFF and \\N{NOT A REAL NAME} for two."

    assert quote_problem(quote, 'PROMPT = "' + quote + '"', "prompt.py 1-1") is None


# The reader: what counts is limit + 1, and every descriptor is closed


def test_a_read_that_lands_on_the_limit_reads_one_more(tmp_path, monkeypatch):
    from fi.alk.harness import model_citation

    (tmp_path / "agent.py").write_bytes(b"x" * 100)
    real_read = os.read
    monkeypatch.setattr(model_citation.os, "read", lambda fd, n: real_read(fd, min(n, 7)))

    assert model_citation.read_source(tmp_path / "agent.py", 49) == b"x" * 50


def test_the_reader_closes_what_it_opens(tmp_path, monkeypatch):
    from fi.alk.harness import model_citation

    (tmp_path / "agent.py").write_bytes(b"x" * 10)
    (tmp_path / "folder").mkdir()
    opened: list[int] = []
    closed: list[int] = []
    real_open, real_close = os.open, os.close
    monkeypatch.setattr(model_citation.os, "open", lambda *a: opened.append(real_open(*a)) or opened[-1])
    monkeypatch.setattr(model_citation.os, "close", lambda fd: closed.append(fd) or real_close(fd))

    model_citation.read_source(tmp_path / "agent.py", 100)
    model_citation.read_source(tmp_path / "folder", 100)

    assert sorted(opened) == sorted(closed) and len(opened) == 2


# Triple quotes count only in languages that have them, and never inside a string or comment


@pytest.mark.parametrize(
    "file, written, line, name",
    [
        pytest.param("llm.py", "parts = r.split('\"\"\"')\nMODEL = \"gpt-4o\"\n", 2, "gpt-4o", id="in-a-one-line-string"),
        pytest.param("llm.py", "# docstrings use \"\"\"\nMODEL = \"gpt-4o\"\n", 2, "gpt-4o", id="in-a-comment"),
        pytest.param("llm.py", "SEP = \"'''\"; MODEL = \"gpt-4o\"\n", 1, "gpt-4o", id="in-a-string-on-the-line"),
        pytest.param("llm.ts", "const prompt = 'Use \"\"\" for blocks';\nconst model = \"gpt-4o\";\n", 2, "gpt-4o", id="typescript"),
        pytest.param("main.go", "var sep = `\"\"\"`\nvar model = \"gpt-4o\"\n", 2, "gpt-4o", id="go"),
        pytest.param("cfg.yaml", "a: '''quoted'''\nmodel: gpt-4o\n", 2, "gpt-4o", id="yaml"),
        pytest.param("llm.py", 'X = """a\nb"""; MODEL = "gpt-4o"\n', 2, "gpt-4o", id="a-block-closing-before-the-value"),
        pytest.param("llm.py", "msg = f'Agent #{n}'; MODEL = \"gpt-4o\"\n", 1, "gpt-4o", id="prefixed-string-with-a-hash"),
        pytest.param("llm.py", "x = a[1]//2; m = \"gpt-4o\"\n", 1, "gpt-4o", id="floor-division-after-a-subscript"),
        pytest.param("llm.py", "n = a//2; model = 'gpt-4o'\n", 1, "gpt-4o", id="floor-division-after-a-name"),
    ],
)
def test_stray_triple_quotes_do_not_hide_the_model(root, file, written, line, name):
    (root / file).write_text(written, encoding="utf-8")

    problems, contract, _ = checked(root, {"name": name, "path": file, "line": line})

    assert problems == []
    assert contract.model is not None and contract.model.name == name


@pytest.mark.parametrize(
    "file, written, line, name",
    [
        pytest.param("llm.py", '"""Uses "gpt-4o".\n"""\n', 1, "gpt-4o", id="a-docstring-opening-on-the-line"),
        pytest.param("llm.py", "X = '''It's a''' # it's \"gpt-4o\"\n", 1, "gpt-4o", id="a-comment-after-a-block"),
        pytest.param("llm.py", 'X = """a\nb"""  # was "gpt-4o"\n', 2, "gpt-4o", id="a-comment-after-a-block-closes"),
        pytest.param("lib.hs", "x' = 1 -- \"gpt-4o\"\n", 1, "gpt-4o", id="haskell-prime"),
        pytest.param("llm.ts", '\t*\tmodel: "gpt-4o"\n', 1, "gpt-4o", id="a-tabbed-block-comment-line"),
        pytest.param("llm.cfg", "; model = gpt-4o\n", 1, "gpt-4o", id="cfg-comment"),
        pytest.param("llm.conf", "; model = gpt-4o\n", 1, "gpt-4o", id="conf-comment"),
    ],
)
def test_more_comments_and_docstrings_are_not_the_model(root, file, written, line, name):
    (root / file).write_text(written, encoding="utf-8")

    problems, _, _ = checked(root, {"name": name, "path": file, "line": line})

    assert problems == [not_named(name, line, file)]


def test_a_crafted_file_of_one_byte_lines_and_triple_quotes_costs_little(root, monkeypatch):
    from fi.alk.harness import model_citation

    # Lines with no triple quote, and lines inside a block without its closing quote, are passed
    # over without a scan. The file fits under the size limit, so it is read, not refused unread.
    half = MIB // 4 - 20
    written = '"""\n' + "x\n" * half + '"""\n' + "y\n" * half + 'MODEL = "gpt-4o"\n'
    assert len(written.encode()) <= model_citation.LARGEST_MODEL_FILE
    (root / "crafted.py").write_text(written, encoding="utf-8")
    line = 2 * half + 3
    scanned = []
    real = model_citation._line_scan

    def counting(*args, **kwargs):
        scanned.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(model_citation, "_line_scan", counting)

    problems, _, _ = checked(root, {"name": "gpt-4o", "path": "crafted.py", "line": line})

    assert problems == []
    # The two triple-quote lines and the cited one, not the million between.
    assert len(scanned) < 20


@pytest.mark.parametrize(
    "file",
    ["notes.org", "rules.mdc", "CHANGELOG", "CHANGELOG.md", "LICENSE", "CONTRIBUTING", "README"],
)
def test_more_prose_files_hold_no_model(root, file):
    (root / file).write_text('# notes\nmodel: "claude-3-opus"\n', encoding="utf-8")

    problems, _, _ = checked(root, {"name": "claude-3-opus", "path": file, "line": 2})

    assert problems == [prose(file)]


def test_a_file_named_after_readme_is_code(root):
    (root / "readme_writer.py").write_text('# writes READMEs\nMODEL = "gpt-4o"\n', encoding="utf-8")

    problems, _, _ = checked(root, {"name": "gpt-4o", "path": "readme_writer.py", "line": 2})

    assert problems == []


@pytest.mark.parametrize(
    "quote, lines, refused",
    [
        pytest.param("You are pair.", (1, 4), True, id="short-and-not-in-the-lines"),
        pytest.param("Be warm and brief.", (6, 12), False, id="short-and-in-the-lines"),
        # Too few letters to say anything: not looked for, like no quote at all.
        pytest.param("TBD", (1, 4), False, id="a-placeholder-with-nothing-held"),
    ],
)
def test_a_short_quote_is_looked_for_whole(tmp_path, root, quote, lines, refused):
    (root / "agent.py").write_text(_BOOKING, encoding="utf-8")

    result = accept_contract(
        payload(
            hard_constraints=["Be polite."],
            system_prompt_excerpt=quote,
            system_prompt_from=[{"path": "agent.py", "start_line": lines[0], "end_line": lines[1]}],
        ),
        tmp_path / "out",
        source_root=root,
    )

    if refused:
        assert text_of(result) == REFUSED + not_the_quote(f"agent.py {lines[0]}-{lines[1]}")
    else:
        assert not result.get("is_error"), result


def test_full_width_digits_hold_their_quote(tmp_path, root):
    (root / "prompt.py").write_text('PROMPT = "Seat at most ８ guests per table tonight."\n', encoding="utf-8")

    result = accept_contract(
        payload(
            hard_constraints=["Be polite."],
            system_prompt_excerpt="Seat at most 8 guests per table tonight.",
            system_prompt_from=[{"path": "prompt.py", "start_line": 1, "end_line": 1}],
        ),
        tmp_path / "out",
        source_root=root,
    )

    assert not result.get("is_error"), result


@pytest.mark.parametrize(
    "file, written, name",
    [
        pytest.param("agent.ts", 'class A { #model = "gpt-4o"; }', "gpt-4o", id="js-private-field"),
        pytest.param("agent.c", '#define MODEL "gpt-4o"', "gpt-4o", id="c-define"),
        pytest.param("main.rs", '#[default = "gpt-4o"] model: String,', "gpt-4o", id="rust-attribute"),
        pytest.param("cfg.yaml", "llm: {url: http://x/#top, model: gpt-4o}", "gpt-4o", id="yaml-url-fragment"),
        pytest.param("cfg.yaml", "llm: {a: 1,#b, model: gpt-4o}", "gpt-4o", id="yaml-hash-without-a-space"),
        pytest.param("agent.ts", '/* the default */ const model = "gpt-4o";', "gpt-4o", id="a-closed-block-comment-before"),
        pytest.param("index.html", '<!-- the default --> <i model="gpt-4o">', "gpt-4o", id="a-closed-markup-comment-before"),
        pytest.param("llm.py", 'm = str("gpt-4o")', "gpt-4o", id="str-as-a-function"),
        pytest.param("GNUmakefile", "MODEL ?= gpt-4o", "gpt-4o", id="gnu-makefile"),
        pytest.param("chat.prompt", "model: googleai/gemini-1.5-pro", "googleai/gemini-1.5-pro", id="dotprompt-frontmatter"),
    ],
)
def test_more_honest_forms_by_language(root, file, written, name):
    (root / file).write_text(f"\n{written}\n", encoding="utf-8")

    problems, contract, _ = checked(root, {"name": name, "path": file, "line": 2})

    assert problems == []
    assert contract.model is not None and contract.model.name == name


@pytest.mark.parametrize(
    "file, written, name",
    [
        pytest.param("agent.ts", 'x = 1; /* "gpt-4o" */ y = 2;', "gpt-4o", id="inside-a-closed-block-comment"),
        pytest.param("agent.py", "x = 1  # it's \"gpt-4o\"", "gpt-4o", id="python-hash"),
        pytest.param("cfg.yaml", 'model: gpt-4o-mini # was "gpt-4o"', "gpt-4o", id="yaml-spaced-hash"),
        pytest.param("agent.ts", 'const m = config?.["gpt-4o"];', "gpt-4o", id="optional-chained-lookup"),
        pytest.param("agent.py", 'm = env.str("gpt-4o")', "gpt-4o", id="str-as-a-method"),
    ],
)
def test_more_comments_and_lookups_by_language(root, file, written, name):
    (root / file).write_text(f"\n{written}\n", encoding="utf-8")

    problems, _, _ = checked(root, {"name": name, "path": file, "line": 2})

    assert problems == [not_named(name, 2, file)]


@pytest.mark.parametrize("file", ["prompt.j2", "prompt.jinja", "prompt.jinja2", "prompt.hbs", "prompt.mustache"])
def test_a_prompt_template_holds_no_model(root, file):
    (root / file).write_text('You are an assistant.\nYou run on "gpt-4o".\n', encoding="utf-8")

    problems, _, _ = checked(root, {"name": "gpt-4o", "path": file, "line": 2})

    assert problems == [prose(file)]


def test_a_short_quote_with_nothing_held_is_looked_for_whole(tmp_path, root):
    (root / "agent.py").write_text(_BOOKING, encoding="utf-8")
    submit = submitter(tmp_path / "out", root)

    result = submit(
        payload(
            hard_constraints=["Be polite."],
            system_prompt_excerpt="You are pair.",
            system_prompt_from=[{"path": "agent.py", "start_line": 1, "end_line": 4}],
        )
    )

    assert text_of(result).startswith(REFUSED + not_the_quote("agent.py 1-4"))


def test_a_long_first_word_is_charged_on_every_try(root):
    from fi.alk.harness.model_citation import quote_problem

    started = time.perf_counter()
    # Without the charge, each of 200,000 tries would compare 200,000 letters.
    answer = quote_problem("a" * 200_000 + " b", "a" * 400_000, "agent.py 1-1")
    took = time.perf_counter() - started

    assert answer is not None
    assert took < QUICK_SECONDS


def test_a_short_unspaced_quote_is_still_searched_with_gaps(tmp_path, root):
    # Six characters, each counted as three letters: long enough to be searched with gaps.
    (root / "prompt.py").write_text('PROMPT = ("你是订餐" f"助手")\n', encoding="utf-8")

    result = accept_contract(
        payload(
            hard_constraints=["Be polite."],
            system_prompt_excerpt="你是订餐助手",
            system_prompt_from=[{"path": "prompt.py", "start_line": 1, "end_line": 1}],
        ),
        tmp_path / "out",
        source_root=root,
    )

    assert not result.get("is_error"), result


@pytest.mark.parametrize(
    "file, written, line, name",
    [
        pytest.param("cfg.yaml", 'note: x """ y\nmodel: gpt-4o\n', 2, "gpt-4o", id="yaml-bare-triple"),
        pytest.param("main.go", 'var s = x + """\nvar model = "gpt-4o"\n', 2, "gpt-4o", id="go-bare-triple"),
    ],
)
def test_triple_quotes_are_tracked_only_where_they_are_strings(root, file, written, line, name):
    (root / file).write_text(written, encoding="utf-8")

    problems, _, _ = checked(root, {"name": name, "path": file, "line": line})

    assert problems == []


def test_a_value_before_a_block_closes_is_text(root):
    (root / "llm.py").write_text('X = """a\nuse "gpt-4o" here"""\n', encoding="utf-8")

    problems, _, _ = checked(root, {"name": "gpt-4o", "path": "llm.py", "line": 2})

    assert problems == [not_named("gpt-4o", 2, "llm.py")]


def test_lines_without_a_triple_quote_are_not_scanned(root, monkeypatch):
    from fi.alk.harness import model_citation

    written = '"""\n' + "x\n" * 499 + '"""\n' + "y\n" * 499 + 'MODEL = "gpt-4o"\n'
    (root / "llm.py").write_text(written, encoding="utf-8")
    scanned: list[str] = []
    real_scan = model_citation._line_scan
    monkeypatch.setattr(
        model_citation, "_line_scan", lambda line, *a, **k: scanned.append(line) or real_scan(line, *a, **k)
    )

    problems, _, _ = checked(root, {"name": "gpt-4o", "path": "llm.py", "line": 1001})

    assert problems == []
    # The block's opening and closing lines, and the cited line: nothing between.
    assert scanned == ['"""', '"""', 'MODEL = "gpt-4o"']


# A short or list quote is held like any other


def test_a_short_quote_is_held_and_its_lines_asked_about(tmp_path, root):
    (root / "agent.py").write_text(_BOOKING, encoding="utf-8")
    destination = tmp_path / "out"
    submit = submitter(destination, root)
    imports = [{"path": "agent.py", "start_line": 1, "end_line": 4}]

    first = submit(
        payload(hard_constraints=["Be polite."], system_prompt_excerpt="Be warm and brief.", system_prompt_from=imports)
    )
    assert text_of(first).startswith(REFUSED + not_the_quote("agent.py 1-4"))
    second = submit(payload(hard_constraints=["Be polite."], system_prompt_from=imports))
    assert text_of(second) == REFUSED + lines_alone("agent.py 1-4", "Be warm and brief.", short=True)
    third = submit(payload(hard_constraints=["Be polite."], system_prompt_from=imports))

    # A quote this short can't stand for the prompt, and lines that twice didn't hold it would be
    # shown as it: no prompt is saved, the lines are on record as unconfirmed, and the reply says
    # so.
    assert not third.get("is_error"), third
    assert text_of(third).endswith(
        "\nsystem_prompt_from: the lines named (agent.py 1-4) are recorded as unconfirmed, since "
        "they don't hold the quote; no prompt is saved, since the quote is too short to stand "
        "for it."
    )
    assert saved(destination)["system_prompt_excerpt"] == ""
    assert saved(destination)["system_prompt_from"] == []
    assert saved(destination)["unconfirmed_prompt_from"] == imports
    # The lines were copied before they were set aside, so the record of it goes with them.
    assert "system_prompt_copied" not in saved(destination)


@pytest.mark.parametrize(
    "fields",
    [
        pytest.param({"system_prompt_excerpt": _BOOKING_QUOTE.split(". ")}, id="a-list"),
        pytest.param({"prompt": _BOOKING_QUOTE.split(". ")}, id="a-list-under-an-alias"),
        pytest.param({"system_prompt": _BOOKING_QUOTE}, id="an-alias"),
    ],
)
def test_a_quote_in_another_shape_is_held(tmp_path, root, fields):
    (root / "agent.py").write_text(_BOOKING, encoding="utf-8")
    submit = submitter(tmp_path / "out", root)
    imports = [{"path": "agent.py", "start_line": 1, "end_line": 4}]

    first = submit(payload(hard_constraints=["Be polite."], system_prompt_from=imports, **fields))
    assert text_of(first).startswith(REFUSED + not_the_quote("agent.py 1-4"))
    second = submit(payload(hard_constraints=["Be polite."], system_prompt_from=imports))

    assert text_of(second).startswith(REFUSED + "system_prompt_from: the lines named (agent.py 1-4) don't hold the quote you gave before")


def test_a_list_quote_that_passes_replaces_the_held_one(tmp_path, root):
    (root / "agent.py").write_text(_BOOKING, encoding="utf-8")
    destination = tmp_path / "out"
    submit = submitter(destination, root)
    prompt = [{"path": "agent.py", "start_line": 6, "end_line": 12}]
    paraphrase = "Acme booking agent: helps guests reserve tables and never shares bookings."

    assert submit(payload(hard_constraints=["Be polite."], system_prompt_excerpt=paraphrase, system_prompt_from=prompt)).get("is_error")
    assert not submit(
        payload(hard_constraints=["Be polite."], prompt=_BOOKING_QUOTE.split(". "), system_prompt_from=prompt)
    ).get("is_error")
    third = submit(payload(hard_constraints=["Be polite."], system_prompt_from=prompt))

    assert not third.get("is_error"), third
    assert saved(destination)["system_prompt_from"] == prompt
    assert "unconfirmed_prompt_from" not in saved(destination)


def test_a_placeholder_with_the_right_lines_saves_no_prompt(tmp_path, root):
    (root / "agent.py").write_text(_BOOKING, encoding="utf-8")
    destination = tmp_path / "out"
    submit = submitter(destination, root)
    prompt = [{"path": "agent.py", "start_line": 6, "end_line": 12}]
    again = payload(hard_constraints=["Be polite."], system_prompt_excerpt="see lines", system_prompt_from=prompt)

    assert submit(again).get("is_error")
    second = submit(again)

    # Lines that don't hold even a placeholder are unconfirmed, however right they are.
    assert not second.get("is_error"), second
    assert saved(destination)["system_prompt_excerpt"] == ""
    assert saved(destination)["system_prompt_from"] == []
    assert saved(destination)["unconfirmed_prompt_from"] == prompt


def test_two_calls_in_one_message_are_each_asked(tmp_path, root):
    (root / "agent.py").write_text(_BOOKING, encoding="utf-8")
    destination = tmp_path / "out"
    server = contract_tools(destination, source_root=root)
    tool = next(one for one in server.tools if one.name == "submit_contract")
    paraphrase = "Acme booking agent: helps guests reserve tables and never shares bookings."
    both = payload(
        hard_constraints=["Be polite."],
        system_prompt_excerpt=paraphrase,
        system_prompt_from=[{"path": "agent.py", "start_line": 6, "end_line": 12}],
    )

    async def send_together():
        return await asyncio.gather(tool.handler(dict(both)), tool.handler(dict(both)))

    first, second = asyncio.run(send_together())

    # Neither had seen a refusal when it was sent, so both are refused. This models a dispatcher
    # that runs one message's calls side by side (ADK, the Vertex backend). The Claude backend runs
    # them one after another, and there the second sees the first's refusal: a known limit.
    assert first.get("is_error") and second.get("is_error")
    assert not (destination / "contract.json").exists()


def test_a_quote_sent_alone_after_its_lines_were_refused_is_not_asked_for_lines(tmp_path, root):
    (root / "agent.py").write_text(_BOOKING, encoding="utf-8")
    destination = tmp_path / "out"
    submit = submitter(destination, root)

    assert submit(
        payload(hard_constraints=["Be polite."], system_prompt_excerpt=_BOOKING_QUOTE,
                system_prompt_from=[{"path": "agent.py", "start_line": 1, "end_line": 4}])
    ).get("is_error")
    second = submit(payload(hard_constraints=["Be polite."], system_prompt_excerpt=_BOOKING_QUOTE))

    assert not second.get("is_error"), second
    assert saved(destination)["system_prompt_excerpt"] == _BOOKING_QUOTE


def test_a_new_quote_with_wrong_lines_after_lines_alone_were_refused_is_kept(tmp_path, root):
    (root / "agent.py").write_text(_BOOKING, encoding="utf-8")
    destination = tmp_path / "out"
    submit = submitter(destination, root)
    imports = [{"path": "agent.py", "start_line": 1, "end_line": 4}]
    quote = "You are Acme's booking agent. Help guests book tables."

    assert not submit(
        payload(hard_constraints=["Be polite."], system_prompt_excerpt=_BOOKING_QUOTE,
                system_prompt_from=[{"path": "agent.py", "start_line": 6, "end_line": 12}])
    ).get("is_error")
    assert submit(payload(hard_constraints=["Be polite."], system_prompt_from=imports)).get("is_error")
    third = submit(payload(hard_constraints=["Be polite."], system_prompt_excerpt=quote, system_prompt_from=imports))

    assert not third.get("is_error"), third
    assert saved(destination)["system_prompt_excerpt"] == quote
    assert saved(destination)["unconfirmed_prompt_from"] == imports


def test_lines_set_aside_in_a_call_refused_for_something_else_are_said(tmp_path, root):
    (root / "agent.py").write_text(_BOOKING, encoding="utf-8")
    submit = submitter(tmp_path / "out", root)
    wrong = payload(
        hard_constraints=["Be polite."],
        system_prompt_excerpt=_BOOKING_QUOTE,
        system_prompt_from=[{"path": "agent.py", "start_line": 1, "end_line": 4}],
    )
    assert submit(wrong).get("is_error")

    second = submit({**wrong, "model": {"name": "gpt-4o", "path": "agent.py", "line": 1}})

    assert "model: the name gpt-4o is not the value written on line 1" in text_of(second)
    assert (
        "system_prompt_from: the lines named (agent.py 1-4) are left out and the quote is kept, "
        "since they don't hold it"
    ) in text_of(second)


# Pins for the line scan


@pytest.mark.parametrize("quote", ['x = "' + '\\"' * 40_000, "x = `" + "\\`" * 40_000])
def test_an_unclosed_string_of_escapes_costs_one_pass(root, quote):
    (root / "crafted.ts").write_text(quote + "\n", encoding="utf-8")

    _, _, took = checked(root, {"name": "gpt-4o", "path": "crafted.ts", "line": 1})

    assert took < QUICK_SECONDS


@pytest.mark.parametrize(
    "file, written, name",
    [
        pytest.param("agent.ts", 'const model = "gpt-4o"; /* fast */', "gpt-4o", id="ts-comment-after"),
        pytest.param("Agent.java", 'String model = "gpt-4o"; /* the default */', "gpt-4o", id="java-comment-after"),
        pytest.param("llm.py", 'MODEL = "gpt-4o"; PROMPT = """', "gpt-4o", id="a-block-opening-after"),
        pytest.param("llm.py", '    * 2, model="gpt-4o")', "gpt-4o", id="python-continuation-star"),
        pytest.param("run.sh", "echo a#b; MODEL=gpt-4o", "gpt-4o", id="shell-hash-in-a-word"),
        pytest.param("run.sh", "ls /*; MODEL=gpt-4o", "gpt-4o", id="shell-slash-star"),
        pytest.param("build.groovy", 'a #b; def model = "gpt-4o"', "gpt-4o", id="groovy-hash"),
        pytest.param("license.py", 'MODEL = "gpt-4o"', "gpt-4o", id="license-py-is-code"),
        pytest.param("readme.py", 'MODEL = "gpt-4o"', "gpt-4o", id="readme-py-is-code"),
        pytest.param("llm.py", "x = rb'Agent #1'; MODEL = \"gpt-4o\"", "gpt-4o", id="two-letter-prefix"),
        pytest.param("llm.py", "x = 'a\\'b # c'; MODEL = \"gpt-4o\"", "gpt-4o", id="escaped-apostrophe"),
        pytest.param("agent.ts", 'u = `${b}//v1`; m = "gpt-4o"', "gpt-4o", id="backtick-string"),
    ],
)
def test_more_honest_lines_after_round_3(root, file, written, name):
    (root / file).write_text(f"\n{written}\n", encoding="utf-8")

    problems, contract, _ = checked(root, {"name": name, "path": file, "line": 2})

    assert problems == []
    assert contract.model is not None and contract.model.name == name


@pytest.mark.parametrize(
    "suffix",
    [".c", ".h", ".cc", ".cpp", ".cxx", ".hpp", ".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx",
     ".java", ".go", ".rs", ".swift", ".kt", ".kts", ".cs", ".scala", ".dart", ".m", ".mm",
     ".groovy", ".gradle"],
)
def test_hash_is_no_comment_in_these_languages(root, suffix):
    (root / f"agent{suffix}").write_text('\na = b #c; m = "gpt-4o"\n', encoding="utf-8")

    problems, _, _ = checked(root, {"name": "gpt-4o", "path": f"agent{suffix}", "line": 2})

    assert problems == []


def test_a_tab_before_hash_starts_a_yaml_comment(root):
    (root / "cfg.yaml").write_text('\nnote: a\t# "gpt-4o"\n', encoding="utf-8")

    problems, _, _ = checked(root, {"name": "gpt-4o", "path": "cfg.yaml", "line": 2})

    assert problems == [not_named("gpt-4o", 2, "cfg.yaml")]


@pytest.mark.parametrize(
    "file, written, name",
    [
        pytest.param("llm.py", 'n = a // 2; model = "gpt-4o"', "gpt-4o", id="python-floor-division-spaced"),
        pytest.param("init.lua", 'local n = #t; model = "gpt-4o"', "gpt-4o", id="lua-length"),
        pytest.param("llm.py", "x = t'Agent #{n}'; MODEL = \"gpt-4o\"", "gpt-4o", id="python-t-string"),
        pytest.param("config.yaml.j2", "model: gpt-4o", "gpt-4o", id="a-config-template"),
    ],
)
def test_more_honest_lines_after_round_3_probes(root, file, written, name):
    (root / file).write_text(f"\n{written}\n", encoding="utf-8")

    problems, contract, _ = checked(root, {"name": name, "path": file, "line": 2})

    assert problems == []
    assert contract.model is not None and contract.model.name == name


@pytest.mark.parametrize(
    "file, written, name",
    [
        pytest.param("env.py", "model = gpt-4o", "gpt-4o", id="env-py-is-code"),
        pytest.param("dockerfile_gen.py", "MODEL = gpt-4o", "gpt-4o", id="dockerfile-py-is-code"),
        pytest.param("agent.js", 'call()// "gpt-4o"', "gpt-4o", id="js-comment-after-a-call"),
        pytest.param("agent.js", 'x = 1// "gpt-4o"', "gpt-4o", id="js-comment-after-a-number"),
        pytest.param("agent.ts", 'x = a[1]// "gpt-4o"', "gpt-4o", id="js-comment-after-a-subscript"),
    ],
)
def test_more_wrong_values_after_round_3_probes(root, file, written, name):
    (root / file).write_text(f"\n{written}\n", encoding="utf-8")

    problems, _, _ = checked(root, {"name": name, "path": file, "line": 2})

    assert problems == [not_named(name, 2, file)]


# Pins for rules the plants found unpinned


@pytest.mark.parametrize(
    "written",
    [
        pytest.param('curl http://x/v1; MODEL="gpt-4o"', id="a-url"),
        pytest.param('cp data/* out; MODEL="gpt-4o"', id="a-glob"),
        pytest.param('n=${#MODELS}; MODEL="gpt-4o"', id="a-length"),
        pytest.param('echo $#; MODEL="gpt-4o"', id="a-count"),
    ],
)
def test_a_script_without_a_suffix_keeps_its_model(root, written):
    (root / "start").write_text(f"#!/bin/sh\n{written}\n", encoding="utf-8")

    problems, contract, _ = checked(root, {"name": "gpt-4o", "path": "start", "line": 2})

    assert problems == []
    assert contract.model is not None and contract.model.name == "gpt-4o"


@pytest.mark.parametrize("prefix", ["rt", "tr", "RT"])
def test_a_raw_template_string_is_a_string(root, prefix):
    (root / "llm.py").write_text(f"\nx = {prefix}'Agent #{{n}}'; MODEL = \"gpt-4o\"\n", encoding="utf-8")

    problems, _, _ = checked(root, {"name": "gpt-4o", "path": "llm.py", "line": 2})

    assert problems == []


def test_a_triple_quote_after_floor_division_opens_a_block(root):
    (root / "llm.py").write_text(
        'half = n // 2; DOC = """\nmodel = "gpt-4o"\n"""\n', encoding="utf-8"
    )

    problems, _, _ = checked(root, {"name": "gpt-4o", "path": "llm.py", "line": 2})

    assert problems == [not_named("gpt-4o", 2, "llm.py")]


def test_a_quote_alone_after_lines_alone_were_refused_is_not_asked_for_lines(tmp_path, root):
    (root / "agent.py").write_text(_BOOKING, encoding="utf-8")
    destination = tmp_path / "out"
    submit = submitter(destination, root)

    assert not submit(
        payload(hard_constraints=["Be polite."], system_prompt_excerpt=_BOOKING_QUOTE,
                system_prompt_from=[{"path": "agent.py", "start_line": 6, "end_line": 12}])
    ).get("is_error")
    assert submit(
        payload(hard_constraints=["Be polite."],
                system_prompt_from=[{"path": "agent.py", "start_line": 1, "end_line": 4}])
    ).get("is_error")
    third = submit(payload(hard_constraints=["Be polite."], system_prompt_excerpt=_BOOKING_QUOTE))

    assert not third.get("is_error"), third
    assert saved(destination)["system_prompt_excerpt"] == _BOOKING_QUOTE


# Lines numbered as the reading numbers them


@pytest.mark.parametrize(
    "written, prompt_line, model_line",
    [
        pytest.param(
            b'# head\nA = 1\x0cB = 2\rC = 3\nNOTE = "a\xe2\x80\xa8b"\n'
            b'PROMPT = "You are Acme\'s booking agent."\nMODEL = "gpt-4o"\n',
            4, 5, id="form-feed-lone-cr-and-u2028",
        ),
        pytest.param(
            b'# head\r\nPROMPT = "You are Acme\'s booking agent."\r\nMODEL = "gpt-4o"\r\n',
            2, 3, id="crlf",
        ),
        pytest.param(
            b'# head\nPROMPT = "You are Acme\'s booking agent."\nMODEL = "gpt-4o"',
            2, 3, id="no-newline-at-the-end",
        ),
    ],
)
def test_lines_are_numbered_at_each_newline(tmp_path, root, written, prompt_line, model_line):
    (root / "agent.py").write_bytes(written)
    destination = tmp_path / "out"

    result = accept_contract(
        payload(
            system_prompt_from=[{"path": "agent.py", "start_line": prompt_line, "end_line": prompt_line}],
            model={"name": "gpt-4o", "path": "agent.py", "line": model_line},
        ),
        destination,
        source_root=root,
    )

    assert not result.get("is_error"), result
    # One plain string is saved as its text; with a lone carriage return, which Python counts as
    # a line end and the copy does not, the lines stay as written.
    kept = (
        'PROMPT = "You are Acme\'s booking agent."'
        if b"\r" in written.replace(b"\r\n", b"")
        else "You are Acme's booking agent."
    )
    assert saved(destination)["system_prompt_excerpt"] == kept
    assert saved(destination)["model"]["line"] == model_line


def test_a_file_ending_in_a_newline_has_no_line_after_it(root):
    (root / "agent.py").write_text('\nMODEL = "gpt-4o"\n', encoding="utf-8")

    problems, _, _ = checked(root, {"name": "gpt-4o", "path": "agent.py", "line": 3})

    assert problems == ["model: line 3 is outside agent.py, which has 2 lines"]


@pytest.mark.parametrize(
    "letter, escaped",
    [
        pytest.param("\U00020000", "\\ud840\\udc00", id="cjk-extension-b"),
        pytest.param("\U0001d400", "\\ud835\\udc00", id="math-bold"),
    ],
)
def test_a_json_escaped_letter_past_ffff_holds_its_quote(letter, escaped):
    from fi.alk.harness.model_citation import quote_problem

    quote = f"Greet each guest as {letter} and seat them at once."
    written = '{"prompt": "' + quote.replace(letter, escaped) + '"}'

    assert quote_problem(quote, written, "prompt.json 1-1") is None


def test_an_escape_past_the_last_character_is_kept_as_written():
    from fi.alk.harness.model_citation import quote_problem

    quote = "Order a table \\U00110000 for two guests tonight."

    assert quote_problem(quote, 'PROMPT = "' + quote + '"', "prompt.py 1-1") is None


@pytest.mark.parametrize(
    "quote, says",
    [
        # 6 letters is the floor of a quote that says something, looked for whole.
        pytest.param("Be kind", True, id="six-letters"),
        pytest.param("Be wry", False, id="five-letters"),
    ],
)
def test_six_letters_say_something(quote, says):
    from fi.alk.harness.model_citation import quote_problem

    assert (quote_problem(quote, 'x = "nothing here"', "a.py 1-1") is not None) == says


def test_sixteen_letters_are_searched_with_gaps():
    from fi.alk.harness.model_citation import quote_pieces, quote_problem

    # 16 letters: words in order, with code between them. 15 would be looked for whole.
    quote = "Be warm and kind now"
    written = 'P = "Be warm " + tone + " and kind now"'

    assert quote_pieces(quote)
    assert quote_problem(quote, written, "a.py 1-1") is None
    assert not quote_pieces("Be warm and kind no")


def test_a_pipe_is_logged_as_not_a_regular_file(tmp_path, caplog):
    from fi.alk.harness.model_citation import read_source

    if not hasattr(os, "mkfifo"):
        pytest.skip("no named pipes here")
    pipe = tmp_path / "pipe"
    os.mkfifo(pipe)
    answer: list[bytes | None] = []
    with caplog.at_level("INFO", logger="fi.alk.harness.model_citation"):
        reading = threading.Thread(target=lambda: answer.append(read_source(pipe, 10)), daemon=True)
        reading.start()
        reading.join(timeout=2)

    assert answer == [None]
    assert [record.getMessage() for record in caplog.records] == [
        "source file not read (not a regular file)"
    ]


@pytest.mark.parametrize(
    "file, written, name",
    [
        pytest.param("init.lua", 'local n = a // 2; model = "gpt-4o"', "gpt-4o", id="lua-floor-division"),
        pytest.param("Makefile", "\techo a#b; MODEL=gpt-4o", "gpt-4o", id="makefile-hash-in-a-word"),
        pytest.param(".flaskenv", "URL=http://x/#a MODEL=gpt-4o", "gpt-4o", id="flaskenv-hash-in-a-word"),
        pytest.param("Dockerfile.dev", "ENV A=a#b MODEL=gpt-4o", "gpt-4o", id="dockerfile-name-hash-in-a-word"),
        pytest.param("run.bash", "echo a#b; MODEL=gpt-4o", "gpt-4o", id="bash-hash-in-a-word"),
        pytest.param("run.zsh", "echo a#b; MODEL=gpt-4o", "gpt-4o", id="zsh-hash-in-a-word"),
        pytest.param("rules.mk", "\techo a#b; MODEL=gpt-4o", "gpt-4o", id="mk-hash-in-a-word"),
        pytest.param("app.dockerfile", "ENV A=a#b MODEL=gpt-4o", "gpt-4o", id="dockerfile-suffix-hash-in-a-word"),
        # prod.env is a .env file, so the name must be its line's own model setting's value (since
        # TH-9042's second round).
        pytest.param("prod.env", "MODEL=gpt-4o # see a#b", "gpt-4o", id="env-suffix-hash-in-a-word"),
        pytest.param("agent.mts", 'class A { #model = "gpt-4o"; }', "gpt-4o", id="mts-private-field"),
        pytest.param("agent.cts", 'this.#model = "gpt-4o";', "gpt-4o", id="cts-private-field"),
        pytest.param("agent.sc", 'val t: A#B = x; val model = "gpt-4o"', "gpt-4o", id="scala-script-type-projection"),
        pytest.param(".env.j2", "MODEL=gpt-4o", "gpt-4o", id="env-template"),
        pytest.param("Dockerfile.j2", "ENV MODEL=gpt-4o", "gpt-4o", id="dockerfile-template"),
        pytest.param(".env.local.j2", "MODEL=gpt-4o", "gpt-4o", id="env-local-template"),
        pytest.param("Dockerfile.dev.j2", "ENV MODEL=gpt-4o", "gpt-4o", id="dockerfile-dev-template"),
        pytest.param("config.yaml.j2", "  - gpt-4o", "gpt-4o", id="yaml-template-list-item"),
        pytest.param("appsettings.json", '"ModelId": "gpt-4o", // the default', "gpt-4o", id="json-comment-after"),
        pytest.param("agent.json", '"url": "http://x//y", "model": "gpt-4o"', "gpt-4o", id="json-slashes-in-a-string"),
    ],
)
def test_more_honest_lines_after_the_settled_round(root, file, written, name):
    (root / file).write_text(f"\n{written}\n", encoding="utf-8")

    problems, contract, _ = checked(root, {"name": name, "path": file, "line": 2})

    assert problems == []
    assert contract.model is not None and contract.model.name == name


@pytest.mark.parametrize(
    "file, written, name",
    [
        pytest.param("appsettings.json", '// "ModelId": "gpt-35-turbo",', "gpt-35-turbo", id="json-line-comment"),
        pytest.param("appsettings.json", '"ModelId": "gpt-4o" /* was "gpt-35-turbo" */', "gpt-35-turbo", id="json-block-comment"),
        pytest.param("agent.json", '"model": "gpt-4o", // "gpt-4-turbo" is slower', "gpt-4-turbo", id="json-comment-after-a-value"),
        pytest.param("agent.json", '* "model": "gpt-4",', "gpt-4", id="json-block-comment-middle-line"),
        pytest.param("dockerfile_gen.py", 'MODEL = DEFAULT#"gpt-4"', "gpt-4", id="python-named-like-a-dockerfile"),
        pytest.param("cfg.yaml", "note: the cart's total # model: 'gpt-4'", "gpt-4", id="a-word-ending-like-a-prefix"),
        pytest.param("cfg.yaml", "note: it_t's ok # model: 'gpt-4'", "gpt-4", id="an-underscore-before-a-prefix"),
        pytest.param("env.rb", "MODEL = gpt-4o", "gpt-4o", id="env-rb-is-code"),
    ],
)
def test_more_wrong_values_after_the_settled_round(root, file, written, name):
    (root / file).write_text(f"\n{written}\n", encoding="utf-8")

    problems, _, _ = checked(root, {"name": name, "path": file, "line": 2})

    assert problems == [not_named(name, 2, file)]


def test_a_python_template_is_text(root):
    (root / "agent.py.j2").write_text('MODEL = "gpt-4o"\n', encoding="utf-8")

    problems, _, _ = checked(root, {"name": "gpt-4o", "path": "agent.py.j2", "line": 1})

    assert problems == [prose("agent.py.j2")]


def test_a_type_projection_does_not_hide_a_triple_quote(root):
    (root / "agent.scala").write_text(
        'val t: A#B = x; val p = """\nmodel = "gpt-4o"\n"""\n', encoding="utf-8"
    )

    problems, _, _ = checked(root, {"name": "gpt-4o", "path": "agent.scala", "line": 2})

    assert problems == [not_named("gpt-4o", 2, "agent.scala")]


# The flows


_SHORT_PROMPT = 'import os\n\nINSTRUCTIONS = "Be warm and brief."\n'
_PARAPHRASE = "The agent books tables for Acme guests, keeps other bookings private, and confirms first."


@pytest.mark.parametrize(
    "source, lines, quote, paraphrase",
    [
        pytest.param(
            _SHORT_PROMPT, (3, 3), "Be warm and brief.",
            "The agent is told to be warm and to keep its answers brief.", id="a-whole-short-prompt",
        ),
        pytest.param(_BOOKING, (6, 12), "Be warm and brief.", _PARAPHRASE, id="one-sentence-of-a-long-prompt"),
        pytest.param(_BOOKING, (6, 12), "be warm and brief", _PARAPHRASE, id="another-case-no-full-stop"),
        pytest.param(_BOOKING, (6, 12), "Be warm ... brief.", _PARAPHRASE, id="a-short-elided-quote"),
    ],
)
@pytest.mark.parametrize("then", ["the-same-again", "the-lines-alone"])
def test_a_short_verbatim_quote_after_a_refused_paraphrase_keeps_the_lines(
    tmp_path, root, source, lines, quote, paraphrase, then
):
    (root / "agent.py").write_text(source, encoding="utf-8")
    destination = tmp_path / "out"
    submit = submitter(destination, root)
    named = [{"path": "agent.py", "start_line": lines[0], "end_line": lines[1]}]

    assert submit(
        payload(hard_constraints=["Be polite."], system_prompt_excerpt=paraphrase, system_prompt_from=named)
    ).get("is_error")
    second = submit(
        payload(hard_constraints=["Be polite."], system_prompt_excerpt=quote, system_prompt_from=named)
    )
    assert not second.get("is_error"), second
    again = (
        payload(hard_constraints=["Be polite."], system_prompt_excerpt=quote, system_prompt_from=named)
        if then == "the-same-again"
        else payload(hard_constraints=["Be polite."], system_prompt_from=named)
    )
    third = submit(again)

    assert not third.get("is_error"), third
    assert saved(destination)["system_prompt_from"] == named
    assert "unconfirmed_prompt_from" not in saved(destination)


def test_a_short_quote_not_in_its_lines_is_still_checked_against_the_held_one(tmp_path, root):
    (root / "agent.py").write_text(_BOOKING, encoding="utf-8")
    destination = tmp_path / "out"
    submit = submitter(destination, root)
    imports = [{"path": "agent.py", "start_line": 1, "end_line": 4}]

    assert submit(
        payload(hard_constraints=["Be polite."], system_prompt_excerpt=_PARAPHRASE,
                system_prompt_from=[{"path": "agent.py", "start_line": 6, "end_line": 12}])
    ).get("is_error")
    second = submit(
        payload(hard_constraints=["Be polite."], system_prompt_excerpt="Be warm and brief.", system_prompt_from=imports)
    )

    assert text_of(second) == REFUSED + lines_alone("agent.py 1-4", _PARAPHRASE)


@pytest.mark.parametrize("lines", [(6, 12), (1, 4)], ids=["the-right-lines", "the-wrong-lines"])
def test_a_null_in_a_list_quote_is_dropped_before_it_is_held(tmp_path, root, lines):
    (root / "agent.py").write_text(_BOOKING, encoding="utf-8")
    destination = tmp_path / "out"
    submit = submitter(destination, root)
    named = [{"path": "agent.py", "start_line": lines[0], "end_line": lines[1]}]

    result = submit(
        payload(hard_constraints=["Be polite."], system_prompt_excerpt=["Be warm", None, "and brief."],
                system_prompt_from=named)
    )

    if lines == (6, 12):
        assert not result.get("is_error"), result
        assert saved(destination)["system_prompt_from"] == named
    else:
        # Refused as this call's own quote, not as one given before with "None" in it.
        assert text_of(result).startswith(REFUSED + not_the_quote("agent.py 1-4"))


def test_a_blank_quote_is_no_quote(tmp_path, root):
    submit = submitter(tmp_path / "out", root)

    result = submit(payload(system_prompt_excerpt="   "))

    assert result.get("is_error")
    assert "no hard_constraints and no system_prompt_excerpt" in text_of(result)
    assert PROMPT_LINES not in text_of(result)


def test_two_quotes_alone_in_one_message_are_each_asked_for_lines(tmp_path, root):
    (root / "agent.py").write_text(_BOOKING, encoding="utf-8")
    destination = tmp_path / "out"
    server = contract_tools(destination, source_root=root)
    tool = next(one for one in server.tools if one.name == "submit_contract")
    both = payload(hard_constraints=["Be polite."], system_prompt_excerpt=_BOOKING_QUOTE)

    async def send_together():
        return await asyncio.gather(tool.handler(dict(both)), tool.handler(dict(both)))

    first, second = asyncio.run(send_together())

    assert PROMPT_LINES in text_of(first) and PROMPT_LINES in text_of(second)
    assert not (destination / "contract.json").exists()


def test_short_lines_set_aside_in_a_call_refused_for_something_else_are_said(tmp_path, root):
    (root / "agent.py").write_text(_BOOKING, encoding="utf-8")
    submit = submitter(tmp_path / "out", root)
    wrong = payload(
        hard_constraints=["Be polite."],
        system_prompt_excerpt="Be warm and brief.",
        system_prompt_from=[{"path": "agent.py", "start_line": 1, "end_line": 4}],
    )
    assert submit(wrong).get("is_error")

    second = submit({**wrong, "model": {"name": "gpt-4o", "path": "agent.py", "line": 1}})

    assert "model: the name gpt-4o is not the value written on line 1" in text_of(second)
    assert (
        "system_prompt_from: the lines named (agent.py 1-4) are recorded as unconfirmed and no "
        "prompt is saved, since they don't hold the quote and it is too short to stand for the "
        "prompt"
    ) in text_of(second)


@pytest.mark.parametrize(
    "fields",
    [
        pytest.param({"system_prompt_excerpt": ["Be warm", "and brief."]}, id="a-list"),
        pytest.param({"prompt": ["Be warm", None, "and brief."]}, id="a-list-with-a-null-under-an-alias"),
        pytest.param({"system_prompt_excerpt": 42}, id="a-number"),
    ],
)
def test_the_held_quote_is_the_quote_the_contract_reads(fields):
    from fi.alk.harness.contract import prompt_quote
    from fi.alk.harness.tools import _without_nulls

    contract = AgentContract.model_validate(_without_nulls(payload(**fields)))

    assert prompt_quote(_without_nulls(payload(**fields))) == contract.system_prompt_excerpt


def test_a_saved_call_that_kept_the_quote_says_so(tmp_path, root):
    (root / "agent.py").write_text(_BOOKING, encoding="utf-8")
    destination = tmp_path / "out"
    submit = submitter(destination, root)
    imports = [{"path": "agent.py", "start_line": 1, "end_line": 4}]
    wrong = payload(hard_constraints=["Be polite."], system_prompt_excerpt=_BOOKING_QUOTE, system_prompt_from=imports)

    assert submit(wrong).get("is_error")
    second = submit(wrong)

    assert not second.get("is_error"), second
    assert text_of(second).endswith(
        "\nsystem_prompt_from: the lines named (agent.py 1-4) are recorded as unconfirmed, since "
        "they don't hold the quote; the quote is the prompt."
    )


# A short quote on its own lines, and its limits


@pytest.mark.parametrize(
    "first_lines, short, line",
    [
        # The quote held from a call with no lines; then a name on the prompt's first line.
        pytest.param(None, "PROMPT", 6, id="a-name-after-a-quote-alone"),
        pytest.param(None, "SYSTEM_PROMPT", 6, id="a-setting-name-after-a-quote-alone"),
        # The quote held from lines that held it; then a sentence repeated in a comment.
        pytest.param((6, 12), "Be warm and brief.", 14, id="a-comment-after-a-confirmed-quote"),
    ],
)
def test_a_short_quote_on_its_own_lines_does_not_replace_a_stronger_one(
    tmp_path, root, first_lines, short, line
):
    (root / "agent.py").write_text(_BOOKING + "\n# Style: Be warm and brief.\n", encoding="utf-8")
    destination = tmp_path / "out"
    submit = submitter(destination, root)
    named = [{"path": "agent.py", "start_line": line, "end_line": line}]
    first = payload(hard_constraints=["Be polite."], system_prompt_excerpt=_BOOKING_QUOTE)
    if first_lines:
        first["system_prompt_from"] = [{"path": "agent.py", "start_line": first_lines[0], "end_line": first_lines[1]}]
    submit(first)

    second = submit(payload(hard_constraints=["Be polite."], system_prompt_excerpt=short, system_prompt_from=named))
    assert text_of(second).startswith(REFUSED + lines_alone(f"agent.py {line}-{line}", _BOOKING_QUOTE))
    third = submit(payload(hard_constraints=["Be polite."], system_prompt_excerpt=short, system_prompt_from=named))

    assert not third.get("is_error"), third
    assert saved(destination)["system_prompt_excerpt"] == _BOOKING_QUOTE
    assert saved(destination)["unconfirmed_prompt_from"] == named


def test_a_padded_short_quote_is_this_calls_own(tmp_path, root):
    (root / "agent.py").write_text(_BOOKING, encoding="utf-8")
    submit = submitter(tmp_path / "out", root)

    result = submit(
        payload(hard_constraints=["Be polite."], system_prompt_excerpt="  Be warm and brief.  ",
                system_prompt_from=[{"path": "agent.py", "start_line": 1, "end_line": 4}])
    )

    assert text_of(result).startswith(REFUSED + not_the_quote("agent.py 1-4"))


@pytest.mark.parametrize(
    "quote, held",
    [
        pytest.param("Be warm ... brief.", True, id="pieces-in-order"),
        pytest.param("brief ... Be warm", False, id="pieces-out-of-order"),
    ],
)
def test_a_short_elided_quote_is_looked_for_piece_by_piece(quote, held):
    from fi.alk.harness.model_citation import quote_problem

    assert (quote_problem(quote, 'P = "Be warm and brief."', "a.py 1-1") is None) == held


def test_the_quote_under_its_own_name_comes_before_an_alias():
    from fi.alk.harness.contract import prompt_quote

    both = payload(system_prompt_excerpt="You are Acme's booking agent.", prompt="Something else entirely.")

    assert prompt_quote(both) == "You are Acme's booking agent."
    assert AgentContract.model_validate(both).system_prompt_excerpt == "You are Acme's booking agent."


@pytest.mark.parametrize(
    "file",
    ["prompts/dockerfile_writer.j2", "prompts/env.system.j2", "prompts/system.prompt.j2", "dockerfile.md"],
)
def test_a_prompt_named_like_configuration_is_text(root, file):
    (root / file).parent.mkdir(parents=True, exist_ok=True)
    (root / file).write_text("You write the deployment.\nmodel: gpt-4o\n", encoding="utf-8")

    problems, _, _ = checked(root, {"name": "gpt-4o", "path": file, "line": 2})

    assert problems == [prose(file)]


def test_a_conf_file_has_no_block_comments(root):
    (root / "site.conf").write_text('\nrewrite ^/(.*)//$ /$1 permanent; set $m "gpt-4o";\n', encoding="utf-8")

    problems, contract, _ = checked(root, {"name": "gpt-4o", "path": "site.conf", "line": 2})

    assert problems == []
    assert contract.model is not None and contract.model.name == "gpt-4o"


def test_a_json_template_keeps_its_comments(root):
    (root / "config.json.j2").write_text('\n// "model": "gpt-4-turbo",\n', encoding="utf-8")

    problems, _, _ = checked(root, {"name": "gpt-4-turbo", "path": "config.json.j2", "line": 2})

    assert problems == [not_named("gpt-4-turbo", 2, "config.json.j2")]


@pytest.mark.parametrize("nothing", ["n / a", "- -", "a b"])
def test_words_that_say_nothing_do_not_replace_the_held_quote(tmp_path, root, nothing):
    (root / "agent.py").write_text(_BOOKING, encoding="utf-8")
    submit = submitter(tmp_path / "out", root)
    submit(payload(hard_constraints=["Be polite."], system_prompt_excerpt=_BOOKING_QUOTE))

    result = submit(
        payload(hard_constraints=["Be polite."], system_prompt_excerpt=nothing,
                system_prompt_from=[{"path": "agent.py", "start_line": 1, "end_line": 4}])
    )

    assert text_of(result) == REFUSED + lines_alone("agent.py 1-4", _BOOKING_QUOTE)


# TH-9042: a model citation never reads a file on the secret list, apart from a .env file's
# line whose setting names a model; and it never tells such a file's length or whether it exists.


@pytest.mark.parametrize(
    "file, written",
    [
        pytest.param(".pgpass", "db:5432:app:admin:changeme", id="pgpass"),
        pytest.param("infra/prod.tfvars", 'db_password = "changeme"', id="tfvars"),
        pytest.param("kubeconfig.yaml", "token: changeme", id="kubeconfig"),
        pytest.param("gcp-key.json", '{"private_key": "changeme"}', id="key-json"),
    ],
)
def test_a_model_citation_never_reads_a_listed_file(root, file, written):
    target = root / file
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(f"{written}\n", encoding="utf-8")

    present, contract, _ = checked(root, {"name": "changeme", "path": file, "line": 1})
    past_the_end, _, _ = checked(root, {"name": "changeme", "path": file, "line": 9})
    target.unlink()
    missing, _, _ = checked(root, {"name": "changeme", "path": file, "line": 1})

    assert present == past_the_end == missing == [kept_out(file)]
    assert contract.model is not None and contract.model.name == "changeme"


def test_a_model_citation_through_a_link_to_a_listed_file_is_refused(root):
    (root / ".pgpass").write_text("db:5432:app:admin:changeme\n", encoding="utf-8")
    (root / "settings.txt").symlink_to(".pgpass")
    (root / "gone.yaml").symlink_to("kubeconfig.yaml")

    linked, _, _ = checked(root, {"name": "changeme", "path": "settings.txt", "line": 1})
    dangling, _, _ = checked(root, {"name": "changeme", "path": "gone.yaml", "line": 1})

    assert linked == [kept_out("settings.txt")]
    assert dangling == [kept_out("gone.yaml")]


def test_a_env_file_cites_a_model_only_on_a_line_that_sets_one(root):
    (root / ".env").write_text(
        "DB_PASSWORD=changeme\nOPENAI_MODEL=gpt-4o\nexport LLM_MODEL=gpt-4o-mini\n", encoding="utf-8"
    )

    password, _, _ = checked(root, {"name": "changeme", "path": ".env", "line": 1})
    model, contract, _ = checked(root, {"name": "gpt-4o", "path": ".env", "line": 2})
    exported, _, _ = checked(root, {"name": "gpt-4o-mini", "path": ".env", "line": 3})
    past_the_end, _, _ = checked(root, {"name": "gpt-4o", "path": ".env", "line": 40})

    assert password == [not_a_model_line(".env", 1)]
    assert model == [] and contract.model is not None and contract.model.path == ".env"
    assert exported == []
    assert past_the_end == ["model: line 40 is outside .env"]


def test_a_env_line_whose_setting_is_not_a_model_is_refused_even_with_a_model_on_it(root):
    (root / ".env.local").write_text("\nURL=http://x/#a MODEL=gpt-4o\n", encoding="utf-8")

    problems, _, _ = checked(root, {"name": "gpt-4o", "path": ".env.local", "line": 2})

    assert problems == [not_a_model_line(".env.local", 2)]


def test_a_source_under_a_listed_folder_still_cites_its_model(tmp_path, monkeypatch):
    source = tmp_path / ".claude" / "worktrees" / "repo"
    source.mkdir(parents=True)
    (source / "agent.py").write_text('MODEL = "gpt-4o"\n', encoding="utf-8")
    monkeypatch.chdir(tmp_path / ".claude")

    relative, _, _ = checked(source, {"name": "gpt-4o", "path": "agent.py", "line": 1})
    absolute, _, _ = checked(source, {"name": "gpt-4o", "path": str(source / "agent.py"), "line": 1})

    assert relative == absolute == []


@pytest.mark.parametrize(
    "written, name",
    [
        pytest.param("AZURE_OPENAI_DEPLOYMENT=gpt4o-prod", "gpt4o-prod", id="azure-deployment"),
        pytest.param("AZURE_OPENAI_DEPLOYMENT_NAME=gpt4o-prod", "gpt4o-prod", id="azure-deployment-name"),
        pytest.param("OPENAI_ENGINE=gpt-4o", "gpt-4o", id="engine"),
        pytest.param("AZURE_OPENAI_ENGINE=gpt4o-prod", "gpt4o-prod", id="azure-engine"),
        pytest.param("LLM=gpt-4o", "gpt-4o", id="llm"),
        pytest.param("DEFAULT_LLM=gpt-4o", "gpt-4o", id="default-llm"),
        pytest.param("export LLM_MODEL=gpt-4o", "gpt-4o", id="exported"),
        pytest.param('OPENAI_MODEL="gpt-4o"', "gpt-4o", id="double-quoted"),
        pytest.param("export OPENAI_MODEL='gpt-4o'  # pinned", "gpt-4o", id="single-quoted-exported"),
        pytest.param("OPENAI_MODEL=gpt-4o # the default", "gpt-4o", id="comment-after"),
    ],
)
def test_a_env_setting_named_for_a_model_by_any_of_its_words_is_accepted(root, written, name):
    (root / ".env").write_text(f"{written}\n", encoding="utf-8")

    problems, _, _ = checked(root, {"name": name, "path": ".env", "line": 1})

    assert problems == []


@pytest.mark.parametrize(
    "written, name",
    [
        pytest.param("VERTEX_MODEL=claude-3-5-sonnet@20240620", "claude-3-5-sonnet@20240620", id="vertex-version"),
        pytest.param("VERTEX_MODEL=claude-3-5-sonnet-v2@latest", "claude-3-5-sonnet-v2@latest", id="vertex-latest"),
        pytest.param("VERTEX_MODEL=mistral-large@2407", "mistral-large@2407", id="vertex-short-version"),
        pytest.param("VERTEX_MODEL=text-bison@001", "text-bison@001", id="vertex-three-digit-version"),
        pytest.param("VERTEX_MODEL=vertex_ai/mistral-large@2407", "vertex_ai/mistral-large@2407", id="vertex-ai-prefix"),
        pytest.param(
            "VERTEX_MODEL=publishers/google/models/gemini-1.0-pro@001",
            "publishers/google/models/gemini-1.0-pro@001",
            id="vertex-publishers-path",
        ),
        pytest.param(
            "VERTEX_MODEL=projects/x/locations/y/publishers/anthropic/models/claude-3-5-sonnet@20240620",
            "projects/x/locations/y/publishers/anthropic/models/claude-3-5-sonnet@20240620",
            id="vertex-full-resource-path",
        ),
        pytest.param("BEDROCK_MODEL=anthropic.claude-3-5-sonnet-20240620-v1:0", "anthropic.claude-3-5-sonnet-20240620-v1:0", id="bedrock-colon"),
    ],
)
def test_a_env_model_name_with_an_at_or_a_colon_of_its_own_is_still_accepted(root, written, name):
    (root / ".env").write_text(f"{written}\n", encoding="utf-8")

    problems, _, _ = checked(root, {"name": name, "path": ".env", "line": 1})

    assert problems == []


def test_a_fullwidth_at_in_a_env_value_is_refused():
    from fi.alk.harness.model_citation import _env_value_is_a_locator

    assert _env_value_is_a_locator("admin\uff20llm.internal")
    assert not _env_value_is_a_locator("claude-3-5-sonnet@20240620")


@pytest.mark.parametrize("file", ["prod.env", "deploy/app.env", ".env.production"])
def test_every_kind_of_env_file_takes_the_same_rule(root, file):
    (root / file).parent.mkdir(parents=True, exist_ok=True)
    (root / file).write_text("DB_PASSWORD=fake-guess\nOPENAI_MODEL=gpt-4o\n", encoding="utf-8")

    accepted, _, _ = checked(root, {"name": "gpt-4o", "path": file, "line": 2})
    refused, _, _ = checked(root, {"name": "fake-guess", "path": file, "line": 1})

    assert accepted == []
    assert refused == [not_a_model_line(file, 1)]


@pytest.mark.parametrize(
    "file, written, name",
    [
        pytest.param(".env", "MODEL_API_KEY=sk-fake-guess", "sk-fake-guess", id="model-key"),
        pytest.param(".env", "LLM_TOKEN=fake-guess", "fake-guess", id="llm-token"),
        pytest.param(".env", "OPENAI_MODEL_PASSWORD=fake-guess", "fake-guess", id="model-password"),
        pytest.param(".env", "LLM_APIKEY=sk-fake-guess", "sk-fake-guess", id="joined-apikey"),
        pytest.param(".env", "MODEL_ACCESSKEY=fake-guess", "fake-guess", id="joined-accesskey"),
        pytest.param(".env", "OPENAI_MODEL_APIKEY=sk-fake-guess", "sk-fake-guess", id="model-joined-apikey"),
        pytest.param(".env", "LLM_PASSWD=fake-guess", "fake-guess", id="joined-passwd"),
        pytest.param(".env", "LLM_KEY=fake-guess", "fake-guess", id="part-key"),
        pytest.param(".env", "MODEL_TOKEN=fake-guess", "fake-guess", id="part-token"),
        pytest.param(".env", "MODEL_SECRET=fake-guess", "fake-guess", id="part-secret"),
        pytest.param(".env", "LLM_PASS=fake-guess", "fake-guess", id="part-pass"),
        pytest.param(".env", "LLM_PWD=fake-guess", "fake-guess", id="part-pwd"),
        pytest.param(".env", "LLM_AUTH=fake-guess", "fake-guess", id="part-auth"),
        pytest.param(".env", "MODEL_CREDENTIAL=fake-guess", "fake-guess", id="part-credential"),
        pytest.param(".env", "LLM_URL=fake-guess", "fake-guess", id="part-url"),
        pytest.param(".env", "MODEL_URI=fake-guess", "fake-guess", id="part-uri"),
        pytest.param(".env", "LLM_DSN=fake-guess", "fake-guess", id="part-dsn"),
        pytest.param(".env", "MODEL_HOST=https://llm.internal/v1", "https://llm.internal/v1", id="url-without-login"),
        pytest.param(".env", "MODEL_SERVER=admin:hunter2@db", "admin:hunter2@db", id="bare-login"),
        pytest.param(".env", "LLM_ENDPOINT=gpt-4o@llm.internal", "gpt-4o@llm.internal", id="user-at-host"),
        pytest.param(".env", "MODEL_ID=gpt-4o@evil.example", "gpt-4o@evil.example", id="model-then-host"),
        # A version is 3 to 8 digits or lowercase `latest`, after a name with no / or :.
        # (user@123 and fakepw@123456 look like model names and are not told
        # apart by shape.)
        pytest.param(".env", "MODEL_SERVER=scott/fakepw@1521", "scott/fakepw@1521", id="login-with-slash-and-port"),
        pytest.param(".env", "MODEL_SERVER=a/b/fakepw@123456", "a/b/fakepw@123456", id="login-with-deeper-path"),
        pytest.param(".env", "MODEL_SERVER=root@0", "root@0", id="login-one-digit-host"),
        pytest.param(".env", "MODEL_SERVER=admin@2130706433", "admin@2130706433", id="login-decimal-ip-host"),
        pytest.param(".env", "MODEL_SERVER=user@LATEST", "user@LATEST", id="login-uppercase-latest"),
        pytest.param(".env", "DB_ENGINE=postgresql", "postgresql", id="database-engine"),
        pytest.param("prod.env", "URL=http://x/#a MODEL=gpt-4o", "gpt-4o", id="env-suffix-url-first"),
        pytest.param(".env", "OPENAI_MODEL=gpt-4o OPENAI_API_KEY=sk-fakeguess1", "sk-fakeguess1", id="second-setting"),
        pytest.param(".env", "OPENAI_MODEL=gpt-4o;OPENAI_API_KEY=sk-fakeguess1", "sk-fakeguess1", id="second-setting-semicolon"),
        pytest.param(".env", 'OPENAI_MODEL="gpt-4o" DB_PASSWORD="fakeguess1"', "fakeguess1", id="second-setting-quoted"),
        pytest.param(".envrc", "export LLM_MODEL=gpt-4o; export DB_PASSWORD=fakeguess1", "fakeguess1", id="envrc-second-export"),
        pytest.param("prod.env", "MODEL_NOTE=a#b OPENAI_API_KEY=sk-fakeguess1", "sk-fakeguess1", id="hash-then-key"),
        pytest.param(".env", 'LLM_CONFIG={"model":"gpt-4o","api_key":"sk-fakeguess1"}', "sk-fakeguess1", id="json-value"),
        pytest.param(".env.yaml", "model: {name: gpt-4o, api_key: sk-fakeguess1}", "sk-fakeguess1", id="flow-mapping"),
        pytest.param(".env", "MODEL_NOTE=a#b MODEL=gpt-4o", "gpt-4o", id="model-as-a-second-setting"),
        # Named like a .env file, so it takes the .env rule (since TH-9042's second round).
        pytest.param(".env_loader.py", 'MODEL = DEFAULT#"gpt-4"', "gpt-4", id="python-named-like-an-env-file"),
        pytest.param(".env.yaml", "DB_PASSWORD: MODELfake123", "MODELfake123", id="colon-setting"),
        pytest.param(".env", "MODELfake123", "MODELfake123", id="no-setting"),
        pytest.param(".env", "OPENAI_MODEL=${DB_PASSWORD:-fakeguess1}", "fakeguess1", id="other-setting-compose-default"),
        pytest.param(".env", 'OPENAI_MODEL="${OPENAI_API_KEY:-sk-fakeguess1}"', "sk-fakeguess1", id="quoted-other-setting-compose-default"),
        # A braced name with a model word but a secret part is still a secret's default.
        pytest.param(".env", "OPENAI_MODEL=${MODEL_API_KEY:-sk-fakeguess1}", "sk-fakeguess1", id="model-secret-compose-default"),
        pytest.param(".env", "CHAT_MODEL=${llm_token:-fakeguess1}", "fakeguess1", id="lowercase-model-secret-compose-default"),
    ],
)
def test_a_env_line_that_holds_a_secret_or_sets_nothing_is_refused(root, file, written, name):
    (root / file).write_text(f"{written}\n", encoding="utf-8")

    problems, _, _ = checked(root, {"name": name, "path": file, "line": 1})

    assert problems == [not_a_model_line(file, 1)]


@pytest.mark.parametrize(
    "written, name",
    [
        pytest.param(
            "MODEL_URL=https://admin:fake@llm.local/v1",
            "https://admin:fake@llm.local/v1",
            id="model-url",
        ),
        pytest.param(
            "MODEL_SERVER=postgres://admin:hunter2@db/app",
            "postgres://admin:hunter2@db/app",
            id="model-server-url-with-login",
        ),
        pytest.param(
            "LLM_ENDPOINT=https://admin:pw@llm.internal/v1",
            "https://admin:pw@llm.internal/v1",
            id="llm-endpoint-url-with-login",
        ),
        pytest.param(
            "DB_ENGINE_URL=postgresql://admin:fake@db/app",
            "postgresql://admin:fake@db/app",
            id="database-engine-url",
        ),
    ],
)
def test_a_env_value_the_credential_scan_masks_is_refused_unshown(root, written, name):
    # A login in a URL is masked by the scan the stored document is cleaned with, so the save
    # refuses it before reading the file, and never repeats it.
    (root / ".env").write_text(f"{written}\n", encoding="utf-8")

    problems, _, _ = checked(root, {"name": name, "path": ".env", "line": 1})

    assert problems == [A_CREDENTIAL_NAME]
    assert name not in "".join(problems)


# A model setting's default, given alone, in each form a default is written in: the save asks
# for the setting, and with it the same line is accepted.


@pytest.mark.parametrize(
    "file, written, setting, name",
    [
        pytest.param(
            "named.py",
            'os.getenv("OPENAI_MODEL", "gpt-4o")',
            "OPENAI_MODEL",
            "gpt-4o",
            id="getenv-default",
        ),
        pytest.param(
            "named.py",
            'config("OPENAI_MODEL", default="gpt-4o")',
            "OPENAI_MODEL",
            "gpt-4o",
            id="decouple-default-keyword",
        ),
        pytest.param(
            "named.py",
            'os.getenv("OPENAI_MODEL", default="gpt-4o")',
            "OPENAI_MODEL",
            "gpt-4o",
            id="getenv-default-keyword",
        ),
        pytest.param(
            "named.py",
            'os.environ.get("OPENAI_MODEL", default="gpt-4o")',
            "OPENAI_MODEL",
            "gpt-4o",
            id="environ-get-default-keyword",
        ),
        pytest.param(
            "run.sh",
            'python run.py --model "${MODEL:-gpt-4o}"',
            "MODEL",
            "gpt-4o",
            id="shell-default",
        ),
        pytest.param(
            ".env", "MODEL=${MODEL:-gpt-4o}", "MODEL", "gpt-4o", id="env-default"
        ),
        pytest.param(
            ".env",
            'OPENAI_MODEL="${OPENAI_MODEL:-gpt-4o}"',
            "OPENAI_MODEL",
            "gpt-4o",
            id="quoted-compose-default",
        ),
        pytest.param(
            ".env",
            "CHAT_MODEL=${DEFAULT_MODEL:-gpt-4o-mini}",
            "DEFAULT_MODEL",
            "gpt-4o-mini",
            id="another-model-setting-default",
        ),
    ],
)
def test_a_models_setting_default_alone_asks_for_the_setting(
    root, file, written, setting, name
):
    (root / file).write_text(f"# settings\n{written}\n", encoding="utf-8")

    alone, _, _ = checked(root, {"name": name, "path": file, "line": 2})
    with_setting, contract, _ = checked(
        root, {"name": name, "setting": setting, "path": file, "line": 2}
    )

    assert alone == [a_settings_default(name, setting, 2, file)]
    assert with_setting == []
    assert (contract.model.setting, contract.model.name) == (setting, name)


def test_a_backup_copy_of_a_credential_file_is_refused(root):
    (root / ".pgpass.bak").write_text("db:5432:app:admin:changeme\n", encoding="utf-8")

    problems, _, _ = checked(root, {"name": "changeme", "path": ".pgpass.bak", "line": 1})

    assert problems == [kept_out(".pgpass.bak")]


@pytest.mark.parametrize(
    "command",
    [
        pytest.param(["python", ".env"], id="listed-file"),
        pytest.param(["python", "--config=.aws/credentials", "app.py"], id="listed-in-flag"),
        pytest.param(["uv", "--directory", ".aws", "python", "credentials"], id="folder-flag"),
    ],
)
def test_a_first_save_whose_runtime_names_a_listed_file_is_refused(tmp_path, root, command):
    destination = tmp_path / "out"

    result = accept_contract(
        payload(runtime={"language": "python", "command": command}),
        destination,
        source_root=root,
    )

    assert result.get("is_error"), result
    assert "kept out of this task" in text_of(result)
    assert not (destination / "contract.json").exists()


def test_a_first_save_with_an_ordinary_runtime_command_is_saved(tmp_path, root):
    destination = tmp_path / "out"

    result = accept_contract(
        payload(runtime={"language": "python", "command": ["python", "agent.py"]}),
        destination,
        source_root=root,
    )

    assert not result.get("is_error"), result
    assert saved(destination)["runtime"]["command"] == ["python", "agent.py"]


def test_a_first_save_whose_command_runs_inline_code_is_refused(tmp_path, root):
    destination = tmp_path / "out"

    result = accept_contract(
        payload(runtime={"language": "python", "command": ["python", "-Bc", "print(1)"]}),
        destination,
        source_root=root,
    )

    assert result.get("is_error"), result
    assert "program as an argument" in text_of(result)
    assert not (destination / "contract.json").exists()


# The setting a model is read from: the line looks it up, and its default, if any, is the name


# The reference agents' own line: the customer sets ANTHROPIC_MODEL, and the value written is
# only what the agent falls back to.
_READ_FROM_A_SETTING = (
    'MODEL = os.getenv("ANTHROPIC_MODEL", "vertex_ai/gemini-3.7-flash")'
)


def test_a_setting_with_a_default_is_kept_with_its_default_as_the_name(root):
    (root / "agent.py").write_text(
        f"import os\n{_READ_FROM_A_SETTING}\n", encoding="utf-8"
    )

    problems, contract, _ = checked(
        root,
        {
            "provider": "anthropic",
            "name": " vertex_ai/gemini-3.7-flash ",
            "setting": " ANTHROPIC_MODEL ",
            "path": "agent.py",
            "line": 2,
        },
    )

    assert problems == []
    assert contract.model.model_dump() == {
        "provider": "anthropic",
        "name": "vertex_ai/gemini-3.7-flash",
        "setting": "ANTHROPIC_MODEL",
        "path": "agent.py",
        "line": 2,
    }


def test_a_setting_with_a_default_is_saved(tmp_path, root):
    (root / "agent.py").write_text(
        f"import os\n{_READ_FROM_A_SETTING}\n", encoding="utf-8"
    )
    destination = tmp_path / "out"
    model = {
        "name": "vertex_ai/gemini-3.7-flash",
        "setting": "ANTHROPIC_MODEL",
        "path": "agent.py",
        "line": 2,
    }

    result = accept_contract(payload(model=model), destination, source_root=root)

    assert not result.get("is_error"), result
    assert saved(destination)["model"] == {"provider": "", **model}


@pytest.mark.parametrize(
    "file, written, setting, name",
    [
        pytest.param(
            "llm.py",
            'MODEL = os.getenv("OPENAI_MODEL")',
            "OPENAI_MODEL",
            "",
            id="getenv-no-default",
        ),
        pytest.param(
            "llm.py",
            'MODEL = os.environ["OPENAI_MODEL"]',
            "OPENAI_MODEL",
            "",
            id="environ-subscript",
        ),
        pytest.param(
            "llm.py",
            "MODEL = os.environ.get('LLM_MODEL', 'gpt-4o')",
            "LLM_MODEL",
            "gpt-4o",
            id="environ-get",
        ),
        pytest.param(
            "llm.py",
            'MODEL = os.getenv("OPENAI_MODEL") or "gpt-4o-mini"',
            "OPENAI_MODEL",
            "gpt-4o-mini",
            id="or-default",
        ),
        pytest.param(
            "llm.ts",
            'const model = process.env["OPENAI_MODEL"] ?? "gpt-4o";',
            "OPENAI_MODEL",
            "gpt-4o",
            id="process-env-subscript",
        ),
        pytest.param(
            "llm.yaml",
            "model: ${OPENAI_MODEL:-gpt-4o}",
            "OPENAI_MODEL",
            "gpt-4o",
            id="compose-default",
        ),
        pytest.param(
            "llm.yaml",
            "model: ${OPENAI_MODEL}",
            "OPENAI_MODEL",
            "",
            id="compose-no-default",
        ),
        # Read in any language, through any helper: the setting is written on the line, outside a
        # comment, and not as a name being set.
        pytest.param(
            "llm.ts",
            'const model = process.env.OPENAI_MODEL ?? "gpt-4o";',
            "OPENAI_MODEL",
            "gpt-4o",
            id="ts-nullish",
        ),
        pytest.param(
            "llm.ts",
            'const model = process.env.OPENAI_MODEL || "gpt-4o";',
            "OPENAI_MODEL",
            "gpt-4o",
            id="ts-or",
        ),
        pytest.param(
            "llm.go", 'model := os.Getenv("OPENAI_MODEL")', "OPENAI_MODEL", "", id="go"
        ),
        pytest.param(
            "llm.rb",
            'MODEL = ENV.fetch("OPENAI_MODEL", "gpt-4o")',
            "OPENAI_MODEL",
            "gpt-4o",
            id="ruby-fetch",
        ),
        pytest.param(
            "llm.rb",
            'MODEL = ENV["OPENAI_MODEL"] || "gpt-4o"',
            "OPENAI_MODEL",
            "gpt-4o",
            id="ruby-or",
        ),
        pytest.param(
            "llm.cs",
            'var model = Environment.GetEnvironmentVariable("OPENAI_MODEL") ?? "gpt-4o";',
            "OPENAI_MODEL",
            "gpt-4o",
            id="csharp",
        ),
        pytest.param(
            "llm.rs",
            'let model = env::var("OPENAI_MODEL").unwrap_or_default();',
            "OPENAI_MODEL",
            "",
            id="rust",
        ),
        pytest.param(
            "llm.java",
            'String model = System.getenv().getOrDefault("OPENAI_MODEL", "gpt-4o");',
            "OPENAI_MODEL",
            "gpt-4o",
            id="java",
        ),
        pytest.param(
            "llm.py",
            'model: str = Field("gpt-4o", alias="OPENAI_MODEL")',
            "OPENAI_MODEL",
            "gpt-4o",
            id="pydantic-alias",
        ),
        pytest.param(
            "llm.py",
            'model: str = Field(default="gpt-4o", env="OPENAI_MODEL")',
            "OPENAI_MODEL",
            "gpt-4o",
            id="pydantic-env",
        ),
        pytest.param(
            "llm.py",
            'MODEL = require_env("OPENAI_MODEL")',
            "OPENAI_MODEL",
            "",
            id="a-helper",
        ),
        pytest.param(
            "llm.py",
            'os.environ.setdefault("OPENAI_MODEL", "gpt-4o")',
            "OPENAI_MODEL",
            "gpt-4o",
            id="setdefault",
        ),
        pytest.param(
            "llm.sh",
            'MODEL="${OPENAI_MODEL:-gpt-4o}"',
            "OPENAI_MODEL",
            "gpt-4o",
            id="shell-default",
        ),
        pytest.param(
            "llm.sh",
            'python run.py --model "$OPENAI_MODEL"',
            "OPENAI_MODEL",
            "",
            id="shell-variable",
        ),
        pytest.param(
            "llm.py",
            "MODEL = settings.OPENAI_MODEL",
            "OPENAI_MODEL",
            "",
            id="a-settings-attribute",
        ),
        pytest.param(
            "llm.py",
            'OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-4o")',
            "OPENAI_MODEL",
            "gpt-4o",
            id="set-from-itself",
        ),
    ],
)
def test_a_setting_the_line_looks_up_is_kept(root, file, written, setting, name):
    (root / file).write_text(f"# settings\n{written}\n", encoding="utf-8")

    problems, contract, _ = checked(
        root, {"name": name, "setting": setting, "path": file, "line": 2}
    )

    assert problems == []
    assert (contract.model.setting, contract.model.name) == (setting, name)


def test_a_setting_with_no_default_is_saved_with_no_name(tmp_path, root):
    (root / "agent.py").write_text(
        'import os\nMODEL = os.getenv("OPENAI_MODEL")\n', encoding="utf-8"
    )
    destination = tmp_path / "out"

    result = accept_contract(
        payload(model={"setting": "OPENAI_MODEL", "path": "agent.py", "line": 2}),
        destination,
        source_root=root,
    )

    assert not result.get("is_error"), result
    assert saved(destination)["model"] == {
        "provider": "",
        "name": "",
        "setting": "OPENAI_MODEL",
        "path": "agent.py",
        "line": 2,
    }


@pytest.mark.parametrize(
    "written",
    [
        pytest.param('MODEL = "gpt-4o"', id="not-on-the-line"),
        pytest.param(
            'MODEL = "gpt-4o"  # os.getenv("OPENAI_MODEL")', id="in-a-comment"
        ),
        pytest.param(
            'MODEL = os.getenv("OPENAI_MODEL_V2", "gpt-4o")', id="a-longer-name"
        ),
        pytest.param(
            'MODEL = os.getenv("AZURE_OPENAI_MODEL", "gpt-4o")',
            id="a-name-ending-in-it",
        ),
        # Written only as a name being set: a constant, a key, a keyword argument.
        pytest.param('OPENAI_MODEL = "gpt-4o"', id="a-constant"),
        pytest.param('CONFIG = {"OPENAI_MODEL": "gpt-4o"}', id="a-key"),
        pytest.param('llm = make(OPENAI_MODEL="gpt-4o")', id="a-keyword-argument"),
        # A constant of the code passed by name: only a name read off something (process.env.X,
        # settings.X), a quoted name, or a shell variable ($X) is read from the environment; a
        # name passed to a call (os.environ.get(X, ...)) is a constant too.
        pytest.param(
            "llm = ChatOpenAI(model=OPENAI_MODEL, temperature=0)",
            id="a-constant-passed",
        ),
        pytest.param('MODEL = OPENAI_MODEL or "gpt-4o"', id="a-constant-used"),
        pytest.param(
            'MODEL = """os.getenv("OPENAI_MODEL", "gpt-4o")"""', id="in-a-text-stretch"
        ),
    ],
)
def test_a_setting_the_line_does_not_look_up_is_refused(root, written):
    (root / "llm.py").write_text(f"import os\n{written}\n", encoding="utf-8")

    problems, _, _ = checked(
        root, {"name": "gpt-4o", "setting": "OPENAI_MODEL", "path": "llm.py", "line": 2}
    )

    assert problems == [not_looked_up("OPENAI_MODEL", 2, "llm.py")]


def test_a_name_with_a_setting_must_be_its_default(root):
    (root / "agent.py").write_text(
        f"import os\n{_READ_FROM_A_SETTING}\n", encoding="utf-8"
    )

    problems, _, _ = checked(
        root,
        {"name": "gpt-5", "setting": "ANTHROPIC_MODEL", "path": "agent.py", "line": 2},
    )

    assert problems == [not_the_default("gpt-5", "ANTHROPIC_MODEL", 2, "agent.py")]


@pytest.mark.parametrize(
    "written, setting",
    [
        # A setting read beside a model named in the code: the name is not the setting's default.
        pytest.param(
            'llm = ChatOpenAI(model="gpt-4o", timeout=int(os.getenv("LLM_TIMEOUT", "30")))',
            "LLM_TIMEOUT",
            id="another-settings-default",
        ),
        pytest.param(
            'llm = ChatOpenAI(model="gpt-4o", base=os.environ["LLM_HOST"])',
            "LLM_HOST",
            id="no-default",
        ),
        pytest.param('MODEL = "OPENAI_MODEL"', "OPENAI_MODEL", id="a-value"),
        pytest.param(
            'MODEL = GenerativeModel("OPENAI_MODEL")',
            "OPENAI_MODEL",
            id="passed-to-another-call",
        ),
        pytest.param(
            'MODEL = os.getenv("OPENAI_MODEL") + "gpt-4o"',
            "OPENAI_MODEL",
            id="joined-not-a-default",
        ),
    ],
)
def test_a_name_that_is_not_the_settings_default_is_refused(root, written, setting):
    (root / "llm.py").write_text(f"import os\n{written}\n", encoding="utf-8")

    problems, _, _ = checked(
        root, {"name": "gpt-4o", "setting": setting, "path": "llm.py", "line": 2}
    )

    assert problems == [not_the_default("gpt-4o", setting, 2, "llm.py")]


@pytest.mark.parametrize(
    "written, setting, name",
    [
        pytest.param(
            'llm = ChatBedrock(model_id="anthropic.claude-3", region_name=os.environ["AWS_REGION"])',
            "AWS_REGION",
            "anthropic.claude-3",
            id="a-region",
        ),
        pytest.param(
            'temperature = float(os.getenv("TEMPERATURE", "0.2"))',
            "TEMPERATURE",
            "0.2",
            id="a-temperature",
        ),
        pytest.param(
            'PROVIDER = os.getenv("PROVIDER_ENGINE", "openai")',
            "PROVIDER_ENGINE",
            "openai",
            id="engine-alone",
        ),
    ],
)
def test_a_setting_whose_name_is_not_a_models_is_refused(root, written, setting, name):
    (root / "llm.py").write_text(f"import os\n{written}\n", encoding="utf-8")

    problems, _, _ = checked(
        root, {"name": name, "setting": setting, "path": "llm.py", "line": 2}
    )

    assert problems == [not_a_model_setting(setting)]


@pytest.mark.parametrize(
    "written, setting",
    [
        pytest.param(
            'model = kwargs.get("model", "gpt-4o")', "model", id="a-keyword-argument"
        ),
        pytest.param(
            'model = MODELS.get("default", "gpt-4o")', "default", id="a-dict-key"
        ),
        pytest.param('model = request.json["model"]', "model", id="a-request-field"),
        pytest.param(
            'MODEL = os.getenv("model_name", "gpt-4o")', "model_name", id="lowercase"
        ),
    ],
)
def test_a_setting_not_written_in_capitals_is_refused(root, written, setting):
    # An environment variable's name is written in capitals: a lowercase one is a key or an
    # argument's name, and the page would say "Set by model".
    (root / "llm.py").write_text(f"import os\n{written}\n", encoding="utf-8")

    problems, _, _ = checked(
        root, {"name": "gpt-4o", "setting": setting, "path": "llm.py", "line": 2}
    )

    assert problems == [SETTING_SHAPE]


# A lookup that black wraps over lines: the statement the cited line starts is read whole.
_WRAPPED = (
    "import os\n"
    "MODEL = os.getenv(\n"
    '    "ANTHROPIC_MODEL", "vertex_ai/gemini-3.7-flash"\n'
    ")\n"
)
_ONE_PER_LINE = (
    "import os\n"
    "MODEL = os.getenv(\n"
    '    "ANTHROPIC_MODEL",\n'
    '    "vertex_ai/gemini-3.7-flash",\n'
    ")\n"
)


@pytest.mark.parametrize(
    "written, line",
    [
        pytest.param(_WRAPPED, 2, id="wrapped-cited-where-it-starts"),
        pytest.param(_WRAPPED, 3, id="wrapped-cited-inside"),
        pytest.param(_ONE_PER_LINE, 2, id="one-per-line-cited-where-it-starts"),
    ],
)
def test_a_lookup_wrapped_over_lines_is_read(root, written, line):
    (root / "agent.py").write_text(written, encoding="utf-8")
    model = {"setting": "ANTHROPIC_MODEL", "path": "agent.py", "line": line}

    with_name, contract, _ = checked(
        root, {**model, "name": "vertex_ai/gemini-3.7-flash"}
    )
    without_name, _, _ = checked(root, model)

    assert with_name == []
    assert contract.model.name == "vertex_ai/gemini-3.7-flash"
    assert without_name == []


def test_a_wrapped_lookup_cited_on_its_defaults_line_is_refused_with_where_to_cite(
    root,
):
    (root / "agent.py").write_text(_ONE_PER_LINE, encoding="utf-8")

    problems, _, _ = checked(
        root,
        {
            "name": "vertex_ai/gemini-3.7-flash",
            "setting": "ANTHROPIC_MODEL",
            "path": "agent.py",
            "line": 4,
        },
    )

    assert problems == [not_looked_up("ANTHROPIC_MODEL", 4, "agent.py")]


def test_a_statement_is_read_no_further_than_its_brackets(root):
    # The next statement's lookup is not this statement's.
    (root / "agent.py").write_text(
        'import os\nMODEL = pick(\n    "gpt-4o"\n)\nOTHER = os.getenv("OPENAI_MODEL", "gpt-4o")\n',
        encoding="utf-8",
    )

    problems, _, _ = checked(
        root, {"setting": "OPENAI_MODEL", "path": "agent.py", "line": 2}
    )

    assert problems == [not_looked_up("OPENAI_MODEL", 2, "agent.py")]


@pytest.mark.parametrize(
    "file, written, setting, name",
    [
        pytest.param(
            "agent.py",
            _READ_FROM_A_SETTING,
            "ANTHROPIC_MODEL",
            "vertex_ai/gemini-3.7-flash",
            id="getenv",
        ),
        pytest.param(
            "agent.ts",
            'const model = process.env.OPENAI_MODEL ?? "gpt-4o";',
            "OPENAI_MODEL",
            "gpt-4o",
            id="ts-nullish",
        ),
        pytest.param(
            "agent.py",
            'MODEL = os.environ.get("LLM_MODEL") or "gpt-4o"',
            "LLM_MODEL",
            "gpt-4o",
            id="or-fallback",
        ),
        pytest.param(
            "agent.yaml",
            "model: ${OPENAI_MODEL:-gpt-4o}",
            "OPENAI_MODEL",
            "gpt-4o",
            id="compose-default",
        ),
    ],
)
def test_a_name_alone_that_is_a_settings_default_is_refused_asking_for_the_setting(
    root, file, written, setting, name
):
    # The original report: the default shown as the model in use. The kit finds the setting on
    # the line, so it asks for it rather than relying on the reader to give it.
    (root / file).write_text(f"# settings\n{written}\n", encoding="utf-8")

    problems, _, _ = checked(root, {"name": name, "path": file, "line": 2})

    assert problems == [a_settings_default(name, setting, 2, file)]


@pytest.mark.parametrize(
    "written",
    [
        pytest.param('model = kwargs.get("model", "gpt-4o")', id="a-keyword-argument"),
        pytest.param(
            'TEMPERATURE = os.getenv("TEMPERATURE", "gpt-4o")',
            id="not-a-models-setting",
        ),
        # A credential passed beside the model as another argument: not its default.
        pytest.param(
            'llm = make_llm(settings.OPENAI_API_KEY, "gpt-4o")',
            id="a-credential-attribute-then-the-model",
        ),
        pytest.param(
            'llm = make_llm(config.OPENAI_MODEL, "gpt-4o")',
            id="a-setting-attribute-then-the-model",
        ),
        pytest.param(
            'llm = make_llm(settings.OPENAI_API_KEY, default="gpt-4o")',
            id="a-credential-attribute-then-a-default-keyword",
        ),
        pytest.param(
            'llm = make_llm(config.OPENAI_MODEL, default="gpt-4o")',
            id="a-setting-attribute-then-a-default-keyword",
        ),
    ],
)
def test_a_name_alone_that_is_the_default_of_no_models_setting_is_kept(root, written):
    (root / "llm.py").write_text(f"import os\n{written}\n", encoding="utf-8")

    problems, contract, _ = checked(
        root, {"name": "gpt-4o", "path": "llm.py", "line": 2}
    )

    assert problems == []
    assert contract.model.name == "gpt-4o"


@pytest.mark.parametrize(
    "written, setting, name",
    [
        pytest.param(
            'MODEL = os.getenv("ANTHROPIC_MODEL", "sk-ant-api03-' + "A" * 90 + '")',
            "ANTHROPIC_MODEL",
            "sk-ant-api03-" + "A" * 90,
            id="a-key-under-a-model-setting",
        ),
        pytest.param(
            'MODEL = "ghp_' + "a1B2" * 9 + '"',
            "",
            "ghp_" + "a1B2" * 9,
            id="a-token-alone",
        ),
    ],
)
def test_a_name_the_credential_scan_masks_is_never_recorded(
    root, written, setting, name
):
    (root / "llm.py").write_text(f"import os\n{written}\n", encoding="utf-8")

    problems, _, _ = checked(
        root, {"name": name, "setting": setting, "path": "llm.py", "line": 2}
    )

    assert problems == [A_CREDENTIAL_NAME]
    assert name not in "".join(problems)


@pytest.mark.parametrize(
    "setting",
    [
        pytest.param("OPENAI-MODEL", id="a-dash"),
        pytest.param("1MODEL", id="starts-with-a-digit"),
        pytest.param("OPENAI MODEL", id="a-space"),
        pytest.param("os.environ", id="a-dot"),
        pytest.param("MODÈLE", id="not-ascii"),
        pytest.param("M" * 256, id="too-long"),
    ],
)
def test_a_setting_not_shaped_like_an_environment_name_is_refused(root, setting):
    problems, _, _ = checked(
        root, {"name": "gpt-4o", "setting": setting, "path": "agent.py", "line": 2}
    )

    assert problems == [SETTING_SHAPE]


def test_a_setting_the_credential_scan_masks_is_refused_unshown(root):
    # In capitals like a real name, so only the scan tells it apart. AWS's documented example key.
    setting = "AKIA" + "IOSFODNN7EXAMPLE"

    problems, _, _ = checked(
        root, {"name": "gpt-4o", "setting": setting, "path": "agent.py", "line": 2}
    )

    assert problems == [
        "model: the setting is shaped like a credential, which is never recorded; leave "
        "model out"
    ]
    assert setting not in "".join(problems)


def test_a_bad_setting_is_refused_once_then_leaves_the_model_out(tmp_path, root):
    destination = tmp_path / "out"
    submit = submitter(destination, root)
    bad = payload(
        hard_constraints=["Be polite."],
        model={
            "provider": "openai",
            "name": "gpt-4o",
            "setting": "OPENAI-MODEL",
            "path": "agent.py",
            "line": 2,
        },
    )

    first = submit(bad)

    assert (
        text_of(first)
        == REFUSED + SETTING_SHAPE + "\n  - " + SETTING_LEFT_OUT_NEXT_TIME
    )
    assert not (destination / "contract.json").exists()

    second = submit(bad)

    assert not second.get("is_error"), second
    # The name passes alone (root's agent.py writes MODEL = "gpt-4o" on line 2), but the reader
    # said the model comes from a setting: an unknown model is left out rather than guessed.
    assert "model" not in saved(destination)


def test_a_setting_refused_twice_with_no_name_leaves_the_model_out(tmp_path, root):
    destination = tmp_path / "out"
    submit = submitter(destination, root)
    bad = payload(
        hard_constraints=["Be polite."],
        model={"setting": "OPENAI-MODEL", "path": "agent.py", "line": 2},
    )

    first = submit(bad)
    assert first.get("is_error")

    second = submit(bad)

    assert not second.get("is_error"), second
    assert "model" not in saved(destination)


def test_a_setting_the_line_does_not_read_leaves_the_model_out_the_second_time(
    tmp_path, root
):
    destination = tmp_path / "out"
    submit = submitter(destination, root)
    unread = payload(
        hard_constraints=["Be polite."],
        model={
            "name": "gpt-4o",
            "setting": "OPENAI_MODEL",
            "path": "agent.py",
            "line": 2,
        },
    )

    first = submit(unread)

    assert text_of(first) == (
        REFUSED
        + not_looked_up("OPENAI_MODEL", 2, "agent.py")
        + "\n  - "
        + SETTING_LEFT_OUT_NEXT_TIME
    )

    second = submit(unread)

    assert not second.get("is_error"), second
    assert "model" not in saved(destination)


def test_a_name_that_is_not_the_default_is_left_out_the_second_time_keeping_the_setting(
    tmp_path, root
):
    (root / "agent.py").write_text(
        f"import os\n{_READ_FROM_A_SETTING}\n", encoding="utf-8"
    )
    destination = tmp_path / "out"
    submit = submitter(destination, root)
    wrong = payload(
        hard_constraints=["Be polite."],
        model={
            "name": "gpt-5",
            "setting": "ANTHROPIC_MODEL",
            "path": "agent.py",
            "line": 2,
        },
    )

    first = submit(wrong)

    assert text_of(first) == (
        REFUSED
        + not_the_default("gpt-5", "ANTHROPIC_MODEL", 2, "agent.py")
        + "\n  - "
        + SETTING_LEFT_OUT_NEXT_TIME
    )

    second = submit(wrong)

    assert not second.get("is_error"), second
    assert saved(destination)["model"] == {
        "provider": "",
        "name": "",
        "setting": "ANTHROPIC_MODEL",
        "path": "agent.py",
        "line": 2,
    }


@pytest.mark.parametrize(
    "name",
    [
        pytest.param("ft:gpt-4o-mini-2024-07-18:acme::9xYz1234", id="fine-tune"),
        pytest.param(
            "meta/llama-2-70b-chat:02e509c789964a7ea8736978a43525956ef40397be9033abf9fd2badfe68c9e3",
            id="a-64-hex-version",
        ),
        pytest.param(
            "arn:aws:bedrock:us-east-1:123456789012:provisioned-model/abc123def456",
            id="bedrock-arn",
        ),
        pytest.param(
            "projects/my-proj/locations/us-central1/endpoints/1234567890123456789",
            id="vertex-endpoint",
        ),
    ],
)
def test_real_model_ids_are_not_taken_for_credentials(root, name):
    (root / "llm.py").write_text(f'# the model\nMODEL = "{name}"\n', encoding="utf-8")

    problems, contract, _ = checked(root, {"name": name, "path": "llm.py", "line": 2})

    assert problems == []
    assert contract.model.name == name


def test_a_setting_read_beside_a_model_named_on_the_line_is_never_kept(tmp_path, root):
    # The reviewed case through the tool: the setting passes alone, but the name refused with it is
    # written on the line as a value, so the setting sits beside the model, not under it.
    (root / "agent.py").write_text(
        'import os\nllm = ChatOpenAI(model="gpt-4o", timeout=int(os.getenv("LLM_TIMEOUT", "30")))\n',
        encoding="utf-8",
    )
    destination = tmp_path / "out"
    submit = submitter(destination, root)
    beside = payload(
        hard_constraints=["Be polite."],
        model={
            "name": "gpt-4o",
            "setting": "LLM_TIMEOUT",
            "path": "agent.py",
            "line": 2,
        },
    )

    first = submit(beside)
    assert first.get("is_error")

    second = submit(beside)

    assert not second.get("is_error"), second
    assert "model" not in saved(destination)


def test_a_typescript_setting_is_saved_through_the_tool(tmp_path, root):
    (root / "agent.ts").write_text(
        'import x from "y";\nconst model = process.env.OPENAI_MODEL ?? "gpt-4o";\n',
        encoding="utf-8",
    )
    destination = tmp_path / "out"
    model = {
        "provider": "openai",
        "name": "gpt-4o",
        "setting": "OPENAI_MODEL",
        "path": "agent.ts",
        "line": 2,
    }

    result = submitter(destination, root)(
        payload(hard_constraints=["Be polite."], model=model)
    )

    assert not result.get("is_error"), result
    assert saved(destination)["model"] == model


def test_a_settings_default_given_alone_twice_leaves_the_model_out(tmp_path, root):
    (root / "agent.py").write_text(
        f"import os\n{_READ_FROM_A_SETTING}\n", encoding="utf-8"
    )
    destination = tmp_path / "out"
    submit = submitter(destination, root)
    alone = payload(
        hard_constraints=["Be polite."],
        model={"name": "vertex_ai/gemini-3.7-flash", "path": "agent.py", "line": 2},
    )

    first = submit(alone)

    assert text_of(first) == (
        REFUSED
        + a_settings_default(
            "vertex_ai/gemini-3.7-flash", "ANTHROPIC_MODEL", 2, "agent.py"
        )
        + "\n  - "
        + _LEFT_OUT_NEXT_TIME
    )

    second = submit(alone)

    assert not second.get("is_error"), second
    assert "model" not in saved(destination)


def test_accept_contract_refuses_a_bad_setting_every_time(tmp_path, root):
    bad = payload(
        model={
            "name": "gpt-4o",
            "setting": "OPENAI-MODEL",
            "path": "agent.py",
            "line": 2,
        }
    )

    for _ in range(2):
        result = accept_contract(bad, tmp_path / "out", source_root=root)
        assert text_of(result) == REFUSED + SETTING_SHAPE
    assert not (tmp_path / "out" / "contract.json").exists()


@pytest.mark.parametrize(
    "setting",
    [
        pytest.param("OPENAI_API_KEY", id="key"),
        pytest.param("HF_TOKEN", id="token"),
        pytest.param("CLIENT_SECRET", id="secret"),
        pytest.param("DB_PASSWORD", id="password"),
        pytest.param("AUTHORIZATION", id="scan-authorization"),
        pytest.param("GOOGLE_CREDENTIALS", id="scan-credentials"),
        pytest.param("openai_api_key", id="lowercase"),
        # Every part the module treats as secret, anywhere in the name.
        pytest.param("DB_PASS", id="pass"),
        pytest.param("DB_PWD", id="pwd"),
        pytest.param("OPENAI_AUTH", id="auth"),
        pytest.param("SENTRY_DSN", id="dsn"),
        pytest.param("LLM_PASSPHRASE", id="passphrase-beside-a-model-word"),
        pytest.param("MODEL_SERVER_URL", id="url-beside-a-model-word"),
        # Rare, and refused whole: a model word doesn't outweigh a secret's part.
        pytest.param("MAX_TOKEN_MODEL", id="token-beside-a-model-word"),
        pytest.param("CHAT_MODEL_KEY", id="key-after-a-model-word"),
    ],
)
def test_a_credential_setting_refuses_the_model_whole(root, setting):
    (root / "agent.py").write_text(
        f'import os\nVALUE = os.getenv("{setting}", "placeholder-value")\n',
        encoding="utf-8",
    )

    problems, _, _ = checked(
        root,
        {
            "name": "placeholder-value",
            "setting": setting,
            "path": "agent.py",
            "line": 2,
        },
    )

    assert problems == [a_credential_setting(setting)]


def test_a_credential_setting_refused_twice_leaves_the_model_out(tmp_path, root):
    (root / "agent.py").write_text(
        'import os\nKEY = os.getenv("OPENAI_API_KEY", "sk-placeholder")\n',
        encoding="utf-8",
    )
    destination = tmp_path / "out"
    submit = submitter(destination, root)
    credential = payload(
        hard_constraints=["Be polite."],
        model={
            "name": "sk-placeholder",
            "setting": "OPENAI_API_KEY",
            "path": "agent.py",
            "line": 2,
        },
    )

    first = submit(credential)

    assert text_of(first) == (
        REFUSED
        + a_credential_setting("OPENAI_API_KEY")
        + "\n  - "
        + _LEFT_OUT_NEXT_TIME
    )

    second = submit(credential)

    # Neither the setting nor the default on that line: dropping the setting leaves a name that
    # is a credential's default, which the line check refuses too.
    assert not second.get("is_error"), second
    assert "model" not in saved(destination)


@pytest.mark.parametrize(
    "file, written, looked_up, name",
    [
        pytest.param(
            "llm.py",
            'KEY = os.getenv("OPENAI_API_KEY", "sk-placeholder")',
            "OPENAI_API_KEY",
            "sk-placeholder",
            id="getenv",
        ),
        pytest.param(
            "llm.py",
            "KEY = os.environ.get('HF_TOKEN', 'hf-placeholder')",
            "HF_TOKEN",
            "hf-placeholder",
            id="environ-get",
        ),
        pytest.param(
            "llm.py",
            'KEY = os.getenv("HF_TOKEN") or "hf-placeholder"',
            "HF_TOKEN",
            "hf-placeholder",
            id="or-fallback",
        ),
        pytest.param(
            "llm.ts",
            'const key = process.env["API_SECRET"] ?? "placeholder";',
            "API_SECRET",
            "placeholder",
            id="nullish-fallback",
        ),
        pytest.param(
            "llm.yaml",
            "token: ${API_SECRET:-placeholder}",
            "API_SECRET",
            "placeholder",
            id="compose-default",
        ),
        pytest.param(
            "llm.py",
            'PW = os.getenv("DB_PASS", "hunter2")',
            "DB_PASS",
            "hunter2",
            id="pass",
        ),
        pytest.param(
            "llm.py",
            'PW = os.getenv("DB_PASS", default="hunter2")',
            "DB_PASS",
            "hunter2",
            id="pass-default-keyword",
        ),
        pytest.param(
            "llm.py",
            'PW = os.getenv("DB_PWD", "hunter2")',
            "DB_PWD",
            "hunter2",
            id="pwd",
        ),
        pytest.param(
            "llm.ts",
            'const auth = process.env.OPENAI_AUTH ?? "hunter2";',
            "OPENAI_AUTH",
            "hunter2",
            id="auth-bare",
        ),
        pytest.param(
            "llm.py",
            'DSN = os.getenv("SENTRY_DSN", "hunter2")',
            "SENTRY_DSN",
            "hunter2",
            id="dsn",
        ),
        pytest.param(
            "llm.py",
            'P = os.getenv("LLM_PASSPHRASE", "hunter2hunter2")',
            "LLM_PASSPHRASE",
            "hunter2hunter2",
            id="passphrase",
        ),
    ],
)
def test_the_default_of_a_credential_lookup_is_never_the_model(
    root, file, written, looked_up, name
):
    (root / file).write_text(f"# settings\n{written}\n", encoding="utf-8")

    problems, _, _ = checked(root, {"name": name, "path": file, "line": 2})

    assert problems == [a_credentials_default(looked_up, 2, file)]
    assert name not in problems[0]


@pytest.mark.parametrize(
    "default", ['"hunter2"', 'default="hunter2"', pytest.param(None, id="no-file")]
)
def test_a_setting_refused_by_its_name_is_refused_before_the_file_is_opened(
    root, default
):
    if default is not None:
        (root / "llm.py").write_text(
            f'import os\nPW = os.getenv("DB_PASS", {default})\n', encoding="utf-8"
        )

    problems, _, _ = checked(
        root, {"name": "hunter2", "setting": "DB_PASS", "path": "llm.py", "line": 2}
    )

    assert problems == [a_credential_setting("DB_PASS")]
    assert "hunter2" not in problems[0]


# A word an argument only shows to people (metavar=) is not the model's setting

SHOWN_WORD = 'p.add_argument("--model", metavar="MODEL", default="gpt-4o")'

# What the check says of gpt-4o alone, of gpt-4o with the word as its setting, and of the word
# as the setting alone.
ONLY_SHOWN = "keep unread unread"
LOOKED_UP = "ask keep keep"
NOT_BESIDE = "keep other keep"
NO_VALUE = "unnamed other keep"


# Python rows that keep dev's answer prove it only if the file parses; these are kept for what
# they test of a file Python does not read, and these parse only from 3.12.
_NOT_PARSED = {"in-braces", "in-parentheses", "in-square-brackets", "an-attribute"}
_PARSED_FROM_312 = {
    "def-type-parameter",
    "starts-in-an-f-string-field",
    "a-quote-inside-an-f-string",
}


def assert_parses(request, text, file="llm.py"):
    row = request.node.callspec.id
    if file.endswith((".py", ".pyi", ".pyw")) and row not in _NOT_PARSED:
        expected = row not in _PARSED_FROM_312 or sys.version_info >= (3, 12)
        assert (parsed(text) is not None) == expected


def answers(root, text, word="MODEL", *, line=1, file="llm.py", name="gpt-4o"):
    """The three answers, each as the word for it that the rows below use."""
    (root / file).write_bytes(text if isinstance(text, bytes) else text.encode("utf-8"))
    words = {
        (): "keep",
        (a_settings_default(name, word, line, file),): "ask",
        (not_looked_up(word, line, file),): "unread",
        (not_the_default(name, word, line, file),): "other",
        (not_named(name, line, file),): "unnamed",
        (read_beside_the_model(word, line, file, line),): "beside",
    }
    given = []
    for fields in ({"name": name}, {"name": name, "setting": word}, {"setting": word}):
        problems, _, _ = checked(root, {**fields, "path": file, "line": line})
        given.append(words.get(tuple(problems), problems))
    return given


def submitted(tmp_path, root, text, *tries, line=1):
    """The model saved after these tries at the save, and what each was told; the model is None
    where the contract was saved without one, and "" where it is not saved yet."""
    (root / "llm.py").write_text(text, encoding="utf-8")
    destination = tmp_path / "out"
    submit = submitter(destination, root)
    told = []
    for fields in tries:
        result = submit(
            payload(
                hard_constraints=["Be polite."],
                model={**fields, "path": "llm.py", "line": line},
            )
        )
        told.append(text_of(result))
        if not result.get("is_error"):
            break
    if not (destination / "contract.json").exists():
        return "", told
    model = saved(destination).get("model")
    if model is not None:
        model = (model.get("name") or "", model.get("setting") or "")
    return model, told


ALONE = {"name": "gpt-4o"}
WITH_MODEL = {"name": "gpt-4o", "setting": "MODEL"}
ONLY_MODEL = {"setting": "MODEL"}
WITH_OPENAI = {"name": "gpt-4o", "setting": "OPENAI_MODEL"}
ONLY_OPENAI = {"setting": "OPENAI_MODEL"}


@pytest.mark.parametrize(
    "tries, model, refused",
    [
        pytest.param([ALONE], ("gpt-4o", ""), 0, id="the-name"),
        pytest.param([ALONE, ALONE], ("gpt-4o", ""), 0, id="the-name-again"),
        pytest.param([WITH_MODEL, ALONE], ("gpt-4o", ""), 1, id="with-the-word-first"),
        pytest.param([ONLY_MODEL, ONLY_MODEL], None, 1, id="only-the-word"),
        pytest.param([WITH_MODEL, WITH_MODEL], None, 1, id="with-the-word-twice"),
    ],
)
def test_a_shown_word_is_not_the_models_setting(tmp_path, root, tries, model, refused):
    kept, told = submitted(tmp_path, root, SHOWN_WORD + "\n", *tries)

    assert kept == model
    assert [not_looked_up("MODEL", 1, "llm.py") in one for one in told] == (
        [True] * refused + [False] * (len(told) - refused)
    )
    assert len(told) == refused + 1


@pytest.mark.parametrize(
    "text, word, line",
    [
        pytest.param(
            'p.a("--m", metavar="MODEL_NAME", default="gpt-4o")\n',
            "MODEL_NAME",
            1,
            id="two-words",
        ),
        pytest.param(
            'p.a("--m", metavar="LLM", default="gpt-4o")\n', "LLM", 1, id="llm"
        ),
        pytest.param(
            "p.a('--m', metavar='MODEL', default='gpt-4o')\n",
            "MODEL",
            1,
            id="single-quotes",
        ),
        pytest.param(
            'p.a("--m", metavar=r"MODEL", default="gpt-4o")\n',
            "MODEL",
            1,
            id="string-prefix",
        ),
        pytest.param(
            'p.a("--m", metavar = "MODEL", default = "gpt-4o")\n',
            "MODEL",
            1,
            id="spaces",
        ),
        pytest.param(
            '@click.option("--m", metavar="MODEL", default="gpt-4o")\ndef f(m): ...\n',
            "MODEL",
            1,
            id="decorator",
        ),
        pytest.param(
            'g(f("--m", metavar="MODEL", default="gpt-4o"))\n', "MODEL", 1, id="nested"
        ),
        pytest.param(
            'p.a(\n    "--m",\n    metavar="MODEL", default="gpt-4o",\n)\n',
            "MODEL",
            3,
            id="wrapped",
        ),
        pytest.param(
            'p.a("--m",\r\n  metavar="MODEL", default="gpt-4o")\r\n',
            "MODEL",
            2,
            id="crlf",
        ),
        pytest.param(
            "f(metavar=" + " " * 60 + '"MODEL", default="gpt-4o")\n',
            "MODEL",
            1,
            id="many-spaces",
        ),
    ],
)
def test_a_default_after_a_shown_word_is_the_model(root, text, word, line):
    assert answers(root, text, word, line=line) == ONLY_SHOWN.split()


def _listed(above):
    """A wrapped call in a list opened ``above`` lines above it, and the line it starts on."""
    return (
        "params = [\n"
        + "    1,\n" * (above - 1)
        + '    click.Option(\n        ["--x"],\n'
        '        metavar="MODEL",\n        default="gpt-4o",\n    ),\n]\n'
    ), above + 1


@pytest.mark.parametrize(
    "text, line, expected",
    [
        pytest.param(
            'p.a("--m", default="gpt-4o", metavar="MODEL")\n',
            1,
            "keep unread unread",
            id="last",
        ),
        pytest.param(
            'p.a(\n    "--m",\n    metavar="MODEL",\n    default="gpt-4o",\n)\n',
            1,
            "unnamed unread unread",
            id="first-line",
        ),
        pytest.param(
            'p.a("--m", metavar="MODEL", type=str, default="gpt-4o")\n',
            1,
            "keep unread unread",
            id="an-argument-between",
        ),
        *(
            pytest.param(
                *_listed(above), "unnamed unread unread", id=f"in-a-list-{above}-above"
            )
            for above in (18, 19, 20, 21)
        ),
    ],
)
def test_a_shown_word_is_refused_as_the_setting(root, text, line, expected):
    assert answers(root, text, line=line) == expected.split()


@pytest.mark.parametrize(
    "text, line, expected",
    [
        pytest.param(
            'p.a(\n    "--m",\n    metavar="MODEL",\n    default="gpt-4o",\n)\n',
            3,
            "unread unread",
            id="wrapped",
        ),
        pytest.param(
            'p.a(\n    "--m",\n    metavar="MODEL"\n)\n',
            3,
            "unread unread",
            id="no-comma",
        ),
    ],
)
def test_a_shown_word_alone_on_its_line_is_not_read(root, text, line, expected):
    assert answers(root, text, line=line)[1:] == expected.split()


@pytest.mark.parametrize("ending", ["py", "pyi", "pyw"])
def test_a_shown_word_in_each_kind_of_python_file(root, ending):
    found = answers(root, SHOWN_WORD + "\n", file=f"llm.{ending}")

    assert found == ONLY_SHOWN.split()


_BODY = 'metavar="OPENAI_MODEL", default="gpt-4o"'
_MODEL_BODY = 'metavar="MODEL", default="gpt-4o"'


@pytest.mark.parametrize(
    "file, text, line, expected",
    [
        pytest.param(
            "llm.py", 'metavar = "OPENAI_MODEL"\n', 1, NO_VALUE, id="a-variable"
        ),
        pytest.param(
            "llm.py", 'dest = "OPENAI_MODEL"\n', 1, NO_VALUE, id="another-variable"
        ),
        pytest.param(
            "llm.py",
            'a, metavar = "OPENAI_MODEL", "x"\n',
            1,
            NO_VALUE,
            id="a-tuple-of-variables",
        ),
        pytest.param(
            "llm.py", 'X = { metavar = "OPENAI_MODEL" }\n', 1, NO_VALUE, id="in-braces"
        ),
        pytest.param(
            "llm.py",
            'x = [metavar="OPENAI_MODEL"]\n',
            1,
            NO_VALUE,
            id="in-square-brackets",
        ),
        pytest.param(
            "llm.py", '(metavar="OPENAI_MODEL")\n', 1, NO_VALUE, id="in-parentheses"
        ),
        pytest.param(
            "llm.py", 'f(x); metavar = "OPENAI_MODEL"\n', 1, NO_VALUE, id="after-a-call"
        ),
        pytest.param(
            "llm.py",
            'f(  # metavar=\n    "OPENAI_MODEL", "gpt-4o")\n',
            1,
            "unnamed keep keep",
            id="in-a-comment",
        ),
        pytest.param(
            "llm.py",
            'class A(Base, metavar="OPENAI_MODEL"): ...\n',
            1,
            NO_VALUE,
            id="a-class",
        ),
        pytest.param("llm.py", f"def read({_BODY}): ...\n", 1, LOOKED_UP, id="def"),
        pytest.param(
            "llm.py", f"def  read({_BODY}): ...\n", 1, LOOKED_UP, id="def-two-spaces"
        ),
        pytest.param(
            "llm.py", f"async def read({_BODY}): ...\n", 1, LOOKED_UP, id="async-def"
        ),
        pytest.param(
            "llm.py",
            f"def read(\n    {_BODY},\n): ...\n",
            2,
            LOOKED_UP,
            id="def-wrapped",
        ),
        pytest.param(
            "llm.py",
            f"def \\\n  f({_BODY}): ...\n",
            2,
            LOOKED_UP,
            id="def-continued",
        ),
        pytest.param(
            "llm.py",
            f"class \\\n  A(B, {_BODY}): ...\n",
            2,
            LOOKED_UP,
            id="class-continued",
        ),
        pytest.param(
            "llm.py",
            "def " + "a" * 100 + f"({_BODY}): ...\n",
            1,
            LOOKED_UP,
            id="def-a-long-name",
        ),
        pytest.param(
            "llm.py", f"def f[T]({_BODY}): ...\n", 1, LOOKED_UP, id="def-type-parameter"
        ),
        pytest.param(
            "llm.py", f"def moélé({_BODY}): ...\n", 1, LOOKED_UP, id="def-an-accent"
        ),
        pytest.param(
            "llm.py", f"f(lambda {_BODY}: 1)\n", 1, "unnamed keep keep", id="lambda"
        ),
        pytest.param(
            "llm.py",
            f"f(lambda a, {_BODY}: 1)\n",
            1,
            "unnamed keep keep",
            id="lambda-second",
        ),
        pytest.param(
            "llm.py",
            f'f(lambda a="b", {_BODY}: 1)\n',
            1,
            "unnamed keep keep",
            id="lambda-after-a-string",
        ),
        pytest.param(
            "llm.py",
            f'f(lambda a="b:c", {_BODY}: 1)\n',
            1,
            "unnamed keep keep",
            id="lambda-a-colon-in-a-string",
        ),
        pytest.param(
            "llm.py",
            f"f(lambda a={{1: 2}}, {_BODY}, x=1: 1)\n",
            1,
            LOOKED_UP,
            id="lambda-a-colon",
        ),
        pytest.param(
            "llm.py",
            f"f(lambda session, request, context, temperature=0.7, top_p=0.9, timeout=30, {_BODY}, x=1: 1)\n",
            1,
            LOOKED_UP,
            id="lambda-long",
        ),
        pytest.param(
            "llm.py",
            f"f(\n    lambda a,\n    b,\n    c,\n    {_BODY}, x=1: 1)\n",
            5,
            LOOKED_UP,
            id="lambda-wrapped",
        ),
        pytest.param(
            "llm.py",
            f"f(lambda x,  # note: here\n  {_BODY}, x=1: 1)\n",
            2,
            LOOKED_UP,
            id="lambda-a-comment",
        ),
        pytest.param(
            "llm.go", 'const (\n\tmetavar = "OPENAI_MODEL"\n)\n', 2, NO_VALUE, id="go"
        ),
        pytest.param(
            "llm.js",
            'const read = (metavar = "OPENAI_MODEL") => process.env[metavar] ?? "gpt-4o"\n',
            1,
            NOT_BESIDE,
            id="javascript-arrow",
        ),
        pytest.param(
            "llm.ts",
            'const m = process.env[(metavar = "OPENAI_MODEL")] ?? "gpt-4o"\n',
            1,
            NOT_BESIDE,
            id="typescript-parentheses",
        ),
        pytest.param(
            "llm.sh", '(\n  metavar="OPENAI_MODEL"\n)\n', 2, NO_VALUE, id="shell"
        ),
        pytest.param(
            "llm.sh",
            'M=$(metavar="OPENAI_MODEL"; echo hi)\n',
            1,
            NO_VALUE,
            id="shell-dollar",
        ),
        pytest.param(
            "llm.sh", 'A=(metavar="OPENAI_MODEL")\n', 1, NO_VALUE, id="shell-array"
        ),
        pytest.param(
            "llm.scala", 'def read(metavar = "OPENAI_MODEL")\n', 1, NO_VALUE, id="scala"
        ),
        pytest.param(
            "llm.cpp",
            'std::string read(const char* metavar = "OPENAI_MODEL", const char* d = "gpt-4o");\n',
            1,
            NOT_BESIDE,
            id="cpp",
        ),
        pytest.param(
            "llm.ini", 'pat = ^(foo\nmetavar = "OPENAI_MODEL"\n', 2, NO_VALUE, id="ini"
        ),
        pytest.param("llm.kt", f'p.a("--m", {_BODY})\n', 1, LOOKED_UP, id="kotlin"),
        pytest.param(
            "llm.ipynb", f'p.a("--m", {_BODY})\n', 1, LOOKED_UP, id="notebook"
        ),
    ],
)
def test_the_same_word_outside_a_python_call_stays_a_setting(
    request, root, file, text, line, expected
):
    assert_parses(request, text, file)
    found = answers(root, text, "OPENAI_MODEL", line=line, file=file)

    assert found == expected.split()


@pytest.mark.parametrize(
    "text, line",
    [
        pytest.param('p.a("--x", metavar="PASSWORD", default="value-9")\n', 1, id="1"),
        pytest.param('p.a("--x", metavar="KEY", default="value-9")\n', 1, id="2"),
        pytest.param('p.a("--x", metavar="DB_URL", default="value-9")\n', 1, id="3"),
        pytest.param('p.a("--x", metavar="API_TOKEN", default="value-9")\n', 1, id="4"),
        pytest.param('p.a("--x", metavar=r"PASSWORD", default="value-9")\n', 1, id="5"),
        pytest.param(
            'p.a(\n    "--x",\n    metavar="PASSWORD", default="value-9",\n)\n',
            3,
            id="6",
        ),
        pytest.param(
            'p.a("--x", type=lambda s: s, metavar="PASSWORD", default="value-9")\n',
            1,
            id="7",
        ),
        pytest.param(
            'p.a("--x", metavar="PASSWORD", default="value-9", help="a\\tb")\n',
            1,
            id="8",
        ),
        pytest.param(
            'p.a("--x", metavar="PASSWORD", default="value-9", help="""a b""")\n',
            1,
            id="9",
        ),
        pytest.param(
            'p.a("--x", metavar="PASSWORD", default="value-9", help="a # b")\n',
            1,
            id="10",
        ),
        pytest.param(
            'p.a("--x", metavar="PASSWORD", default="value-9", help=f"{a} b")\n',
            1,
            id="11",
        ),
        pytest.param(
            'typer.Option[str]("--x", metavar="PASSWORD", default="value-9")\n',
            1,
            id="12",
        ),
    ],
)
def test_no_model_is_saved_beside_these_words(request, tmp_path, root, text, line):
    assert_parses(request, text)
    model, told = submitted(
        tmp_path, root, text, {"name": "value-9"}, {"name": "value-9"}, line=line
    )

    assert model is None
    assert all("value-9" not in one for one in told)


def _on_and_off(monkeypatch, root, text, line):
    """The answers with the rule and, after it, with a rule that finds no shown word."""
    with_it = answers(root, text, line=line)
    monkeypatch.setattr(
        model_citation, "_shown_places", lambda tree, lines, cited: None
    )
    return with_it, answers(root, text, line=line)


@pytest.mark.parametrize(
    "text, line",
    [
        pytest.param(f'p.a("--m", {_MODEL_BODY}, help="name or URL")\n', 1, id="1"),
        pytest.param(f'p.a("--m", {_MODEL_BODY}, type=parse_url)\n', 1, id="2"),
        pytest.param(f'p.a("--m", {_MODEL_BODY})  # the url\n', 1, id="3"),
        pytest.param(f"f({_MODEL_BODY}, max_tokens=5)\n", 1, id="4"),
        pytest.param(
            f'p.a(\n    "--m",\n    {_MODEL_BODY},\n    help="the URL",\n)\n', 3, id="5"
        ),
        pytest.param(
            f'p.a(\n    "--m",\n    {_MODEL_BODY},\n    nargs=1,\n    type=parse_url,\n)\n',
            3,
            id="6",
        ),
        pytest.param(
            f'p.a(\n    "--m",\n    {_MODEL_BODY},\n    help=(\n'
            + '        "t"\n' * 22
            + '        "the URL"\n    ),\n)\n',
            3,
            id="7",
        ),
        pytest.param(f'x = parse_url + \\\n    p.a("--m", {_MODEL_BODY})\n', 2, id="8"),
        pytest.param(
            '@click.command()\n@click.option("--model", '
            f"{_MODEL_BODY})\n"
            '@click.option("--key", envvar="OPENAI_API_KEY")\ndef main(model, key): ...\n',
            2,
            id="9",
        ),
    ],
)
def test_the_rule_does_nothing_there(request, monkeypatch, root, text, line):
    assert_parses(request, text)
    on, off = _on_and_off(monkeypatch, root, text, line)

    assert on == off


@pytest.mark.parametrize(
    "text",
    [
        pytest.param(f'p.a("--m", type=lambda s: s, {_MODEL_BODY})\n', id="lambda"),
        pytest.param(f'p.a("--m", {_MODEL_BODY}, help="a\\tb")\n', id="a-backslash"),
        pytest.param(
            f'p.a("--m", {_MODEL_BODY}, help="""a b""")\n', id="a-triple-quote"
        ),
        pytest.param(
            f"p.a('--m', {_MODEL_BODY}, help='''a b''')\n", id="a-single-triple-quote"
        ),
        pytest.param(f'p.a("--m", {_MODEL_BODY}, help=f"{{a}} b")\n', id="an-f-string"),
        pytest.param(f'p.a("-f", {_MODEL_BODY})\n', id="a-short-option"),
        pytest.param(f'p.a("--m", {_MODEL_BODY}, help="a # b")\n', id="a-hash"),
        pytest.param(f'p.a("--m", {_MODEL_BODY}, help="<!-- b")\n', id="an-open-tag"),
        pytest.param(
            'f (metavar="MODEL", default="gpt-4o")\n', id="a-space-before-the-bracket"
        ),
        pytest.param(
            'p.a("--m", type=lambda s: s, metavar="MODEL", default="gpt-4o")\n',
            id="a-lambda-before",
        ),
        pytest.param(
            'f(lambda x: x, metavar="MODEL", default="gpt-4o")\n',
            id="a-positional-lambda-before",
        ),
    ],
)
def test_a_shown_word_beside_any_other_text_of_the_call_is_set_aside(root, text):
    assert answers(root, text) == ONLY_SHOWN.split()


def test_a_t_string_is_read_only_by_a_python_that_reads_it(root):
    text = f'p.a("--m", {_MODEL_BODY}, help=t"{{a}} b")\n'
    reads = sys.version_info >= (3, 14)

    assert (parsed(text) is not None) == reads
    assert answers(root, text) == (ONLY_SHOWN if reads else LOOKED_UP).split()


def _same_word(gap, cited):
    """The word given to metavar= and, ``gap`` lines of help below it, to envvar=."""
    help_lines = '        "text"\n' * gap
    if cited == 1:
        return (
            f'@c.option("--x", {_BODY}, help=(\n{help_lines}), envvar="OPENAI_MODEL")\n'
            "def f(): ...\n"
        )
    return (
        f'@c.option(\n    "--x",\n    {_BODY},\n    help=(\n{help_lines}    ),\n'
        '    envvar="OPENAI_MODEL",\n)\ndef f(): ...\n'
    )


_IN_A_LIST = (
    "p = [\n" + "    1,\n" * 17 + f'    c.Option(\n        ["--x"],\n        {_BODY},\n'
    '        help="a",\n        envvar="OPENAI_MODEL",\n    ),\n]\n'
)
_CONTINUED = 'help="text :) \\\nmore",'


@pytest.mark.parametrize(
    "text, line",
    [
        *(
            pytest.param(
                f'f("--m", metavar="MODEL", {argument}="OPENAI_MODEL", default="gpt-4o")\n',
                1,
                id=f"{argument}-after",
            )
            for argument in ("envvar", "env", "alias", "validation_alias")
        ),
        pytest.param(
            'p.a("--m", metavar="MODEL", default=os.getenv("OPENAI_MODEL", default="gpt-4o"))\n',
            1,
            id="read-in-the-default",
        ),
        *(
            pytest.param(
                f'f("--m", {argument}="OPENAI_MODEL", {_BODY})\n',
                1,
                id=f"same-word-{argument}",
            )
            for argument in ("envvar", "env", "alias", "dest")
        ),
        pytest.param(
            f'o("--m", "OPENAI_MODEL", {_BODY})\n', 1, id="same-word-positional"
        ),
        pytest.param(
            f'@c.option(\n    "--m",\n    envvar="OPENAI_MODEL",\n    {_BODY},\n)\n'
            "def f(): ...\n",
            4,
            id="same-word-wrapped",
        ),
        pytest.param(_same_word(17, 3), 3, id="same-word-17-lines-below"),
        pytest.param(_same_word(20, 1), 1, id="same-word-20-lines-below"),
        pytest.param(_IN_A_LIST, 21, id="same-word-in-a-list-18-above"),
        pytest.param(
            f'@o(\n"--x",\n{_BODY},\n{_CONTINUED}\nenvvar="OPENAI_MODEL",\n)\n'
            "def f(): ...\n",
            3,
            id="a-continued-string-between",
        ),
        pytest.param(
            f'@o("--x", {_BODY}, {_CONTINUED} envvar="OPENAI_MODEL")\ndef f(): ...\n',
            1,
            id="a-continued-string-on-one-line",
        ),
        pytest.param(
            f'@o(\n"--x",\n{_BODY},\nhelp=f"{{d["a)"]}}",\nenvvar="OPENAI_MODEL",\n)\n'
            "def f(): ...\n",
            3,
            id="a-quote-inside-an-f-string",
        ),
        pytest.param(
            f'@o(\n"--x",\n{_BODY},\nhelp="""q\\""" ) """,\nenvvar="OPENAI_MODEL", # "\n)\n'
            "def f(): ...\n",
            3,
            id="an-escaped-triple-quote",
        ),
        pytest.param(
            f'@o(\n"--x",\n{_BODY},\na="""m\n ) " \n""", b=("g" ")"),\nenvvar="OPENAI_MODEL", # "\n)\n'
            "def f(): ...\n",
            3,
            id="after-a-triple-quotes-end",
        ),
        pytest.param(
            f'p.a("--m", {_BODY}, flags=A &# x)\n    B, envvar="OPENAI_MODEL")\n',
            1,
            id="a-comment-after-an-ampersand",
        ),
        pytest.param(
            f'p.a("--m", {_BODY}, r="x"in\'#\', n=max(\n    1, 2),\n    envvar="OPENAI_MODEL")\n',
            1,
            id="a-hash-in-a-string-after-a-keyword",
        ),
        pytest.param(
            f'p.a("--m", {_BODY}, r=x or\'"\', # a)\n    envvar="OPENAI_MODEL")\n',
            1,
            id="a-quote-in-a-string-after-a-keyword",
        ),
        pytest.param(
            f'p.a("--m", {_BODY}, r=x or\'`\', # a)\n    envvar="OPENAI_MODEL")\n',
            1,
            id="a-backtick-in-a-string-after-a-keyword",
        ),
        pytest.param(
            f'p.a("--m", {_BODY}, # c\r n=max(\n    1, 2),\n    envvar="OPENAI_MODEL")\n',
            1,
            id="after-a-lone-carriage-return",
        ),
        pytest.param(
            'p.a("--m", envvar="OPENAI_MODEL", help="usage) \\\n  f( see",\n'
            f"  {_BODY})\n",
            3,
            id="starts-in-a-continued-string",
        ),
        pytest.param(
            'p.a("--m", envvar="OPENAI_MODEL", help="usage) \\\n  f( see",\n'
            + "".join(f"  a{n}=1,\n" for n in range(19))
            + f"  {_BODY})\n",
            22,
            id="starts-in-a-continued-string-21-lines-above",
        ),
        pytest.param(
            'p.a("--m", envvar="OPENAI_MODEL", help="one) \\\ntwo",\n'
            f"    **o({_BODY}))\n",
            3,
            id="an-inner-call-after-a-continued-string",
        ),
        pytest.param(
            "h = \"usage: \\\n  f(metavar='OPENAI_MODEL', default='gpt-4o')\"\n",
            2,
            id="a-word-in-a-continued-string",
        ),
        pytest.param(
            f'o(envvar="OPENAI_MODEL", help=f"{{")" +\n y}} f(g( see",\n{_BODY})\n',
            3,
            id="starts-in-an-f-string-field",
        ),
        pytest.param(f"f(x\u0301{_BODY})\n", 1, id="a-combining-accent-before-it"),
        pytest.param(f"f(x\u00b7{_BODY})\n", 1, id="a-middle-dot-before-it"),
    ],
)
def test_a_shown_word_hides_no_setting_the_call_reads(request, root, text, line):
    assert_parses(request, text)
    found = answers(root, text, "OPENAI_MODEL", line=line)

    assert found == LOOKED_UP.split()


def test_of_two_owners_the_one_that_is_looked_up_is_asked_for(root):
    (root / "llm.py").write_text(
        'f(metavar="MODEL", default="gpt-4o"); g("OPENAI_MODEL", default="gpt-4o")\n',
        encoding="utf-8",
    )

    problems, _, _ = checked(root, {"name": "gpt-4o", "path": "llm.py", "line": 1})

    assert problems == [a_settings_default("gpt-4o", "OPENAI_MODEL", 1, "llm.py")]


@pytest.mark.parametrize(
    "tries, model",
    [
        pytest.param([ALONE, ALONE], None, id="the-name-twice"),
        pytest.param(
            [ALONE, WITH_OPENAI], ("gpt-4o", "OPENAI_MODEL"), id="then-with-it"
        ),
        pytest.param([WITH_OPENAI], ("gpt-4o", "OPENAI_MODEL"), id="with-it"),
        pytest.param([ONLY_OPENAI], ("", "OPENAI_MODEL"), id="only-it"),
    ],
)
def test_the_setting_a_call_also_shows_is_saved(tmp_path, root, tries, model):
    text = f'@c.option("--m", envvar="OPENAI_MODEL", {_BODY})\ndef main(m): ...\n'

    assert parsed(text) is not None
    assert submitted(tmp_path, root, text, *tries)[0] == model


@pytest.mark.parametrize(
    "text, word, expected",
    [
        pytest.param(
            'f("--m", dest="MODEL", default="gpt-4o")\n', "MODEL", LOOKED_UP, id="dest"
        ),
        pytest.param(
            'f(help="MODEL", default="gpt-4o")\n', "MODEL", LOOKED_UP, id="help"
        ),
        pytest.param(
            'Param(name="MODEL", default="gpt-4o")\n', "MODEL", LOOKED_UP, id="name"
        ),
        pytest.param(
            'Prompt.ask("LLM", default="gpt-4o")\n',
            "LLM",
            LOOKED_UP,
            id="no-argument-name",
        ),
        pytest.param(
            'f(xmetavar="MODEL", default="gpt-4o")\n',
            "MODEL",
            LOOKED_UP,
            id="a-longer-name",
        ),
        pytest.param(
            'f(a.metavar="MODEL", default="gpt-4o")\n',
            "MODEL",
            LOOKED_UP,
            id="an-attribute",
        ),
        pytest.param(
            'p.a("--m", metavar="MODEL", default="gpt-4o", help="MODEL to use")\n',
            "MODEL",
            LOOKED_UP,
            id="the-word-in-a-help-text",
        ),
        pytest.param(
            'p.a("--m", metavar="MODEL", default="gpt-4o")  # MODEL\n',
            "MODEL",
            LOOKED_UP,
            id="the-word-in-a-comment",
        ),
        pytest.param(
            'MODEL = p.a("--m", metavar="MODEL", default="gpt-4o")\n',
            "MODEL",
            LOOKED_UP,
            id="the-word-as-a-variable",
        ),
        pytest.param(
            'p.a("--m", metavar=f"MODEL", default="gpt-4o")\n',
            "MODEL",
            LOOKED_UP,
            id="an-f-string",
        ),
        pytest.param(
            'f(metavar=("MODEL", "T"), default="gpt-4o")\n',
            "MODEL",
            NOT_BESIDE,
            id="a-tuple",
        ),
        pytest.param(
            'f(metavar=_("MODEL"), default="gpt-4o")\n',
            "MODEL",
            NOT_BESIDE,
            id="translated",
        ),
    ],
)
def test_what_is_not_plainly_a_shown_word_is_answered_as_before(
    request, root, text, word, expected
):
    assert_parses(request, text)
    assert answers(root, text, word) == expected.split()


@pytest.mark.parametrize(
    "text, expected",
    [
        pytest.param(
            'x = opt(metavar="OPENAI_MODEL"); ChatOpenAI(model="gpt-4o", timeout=os.getenv("OPENAI_MODEL"))\n',
            "keep",
            id="read-beside-it",
        ),
        pytest.param(
            'x = opt(metavar="OPENAI_MODEL", model="gpt-4o"); y = os.getenv("OPENAI_MODEL")\n',
            "beside",
            id="shown-beside-it",
        ),
    ],
)
def test_a_setting_beside_a_model_is_answered_as_before(request, root, text, expected):
    assert_parses(request, text)
    assert answers(root, text, "OPENAI_MODEL")[2] == expected


_ENVVAR_FIRST = (
    '@c.option("--m", envvar="OPENAI_MODEL", metavar="MODEL", default="gpt-4o")\n'
    "def main(m): ...\n"
)
_ENVVAR_LAST = (
    '@c.option("--m", metavar="MODEL", default="gpt-4o", envvar="OPENAI_MODEL")\n'
    "def main(m): ...\n"
)


@pytest.mark.parametrize(
    "text, tries, model",
    [
        pytest.param(_ENVVAR_FIRST, [ALONE], ("gpt-4o", ""), id="1-name"),
        pytest.param(
            _ENVVAR_FIRST, [WITH_OPENAI, WITH_OPENAI], None, id="1-both-twice"
        ),
        pytest.param(
            _ENVVAR_FIRST, [ONLY_OPENAI], ("", "OPENAI_MODEL"), id="1-setting"
        ),
        pytest.param(_ENVVAR_LAST, [ALONE], ("gpt-4o", ""), id="2-name"),
    ],
)
def test_argument_order(tmp_path, root, text, tries, model):
    assert submitted(tmp_path, root, text, *tries)[0] == model


@pytest.mark.parametrize(
    "text",
    [
        pytest.param("def" + " " * 80 + f"f({_BODY}): ...\n", id="def-many-spaces"),
        pytest.param(
            "def" + " " * 20 + "a" * 60 + f"({_BODY}): ...\n",
            id="def-spaces-and-a-long-name",
        ),
        pytest.param(f"def néw({_BODY}): ...\n", id="def-a-combining-accent"),
        pytest.param(f"match x:\n    case Foo({_BODY}): ...\n", id="case"),
    ],
)
def test_a_parameters_default_or_a_pattern_is_not_a_shown_word(root, text):
    line = text.count("\n")

    assert parsed(text) is not None
    assert answers(root, text, "OPENAI_MODEL", line=line) == LOOKED_UP.split()


@pytest.mark.parametrize("default", ['"gpt-4o"', 'default="gpt-4o"'])
def test_a_setting_read_off_something_is_kept_with_the_default_after_it(root, default):
    found = answers(
        root, f"make_llm(settings.OPENAI_MODEL, {default})\n", "OPENAI_MODEL"
    )

    assert found[:2] == ["keep", "keep"]


def test_a_spaced_default_is_the_settings(root):
    found = answers(root, 'env("OPENAI_MODEL", default = "gpt-4o")\n', "OPENAI_MODEL")

    assert found[:2] == ["ask", "keep"]


def test_a_spaced_default_is_not_saved_beside_these_words(tmp_path, root):
    model, told = submitted(
        tmp_path,
        root,
        'env("DB_PASS", default = "value-9")\n',
        {"name": "value-9"},
        {"name": "value-9"},
    )

    assert model is None
    assert all("value-9" not in one for one in told)


@pytest.mark.parametrize("argument", ["default_model=", "default: ", "fallback="])
def test_only_default_is_read_as_the_settings_default(root, argument):
    found = answers(root, f'env("OPENAI_MODEL", {argument}"gpt-4o")\n', "OPENAI_MODEL")

    assert found[0] == "keep"


_N = 100_000


@pytest.mark.parametrize("setting", ["", "MODEL"])
@pytest.mark.parametrize(
    "text, line",
    [
        pytest.param(
            "f(" + 'metavar="MODEL", ' * (_N // 17) + 'default="gpt-4o")\n',
            1,
            id="one-call",
        ),
        pytest.param(
            'f(metavar="MODEL", ' * 2000 + 'default="gpt-4o"' + ")" * 2000 + "\n",
            1,
            id="nested",
        ),
        pytest.param(
            "(" * _N + 'metavar="MODEL", default="gpt-4o"\n', 1, id="bare-brackets"
        ),
        pytest.param(
            "f(" * (_N // 2) + 'metavar="MODEL", default="gpt-4o"\n', 1, id="calls"
        ),
        pytest.param(
            "f("
            + "".join(
                f'metavar="MODEL_{i}", default="gpt-4o", ' for i in range(_N // 38)
            )
            + ")\n",
            1,
            id="many-owners",
        ),
        pytest.param(
            "f("
            + ", ".join(f"a{i}" for i in range(_N // 8))
            + ', metavar="MODEL", default="gpt-4o")\n',
            1,
            id="many-names",
        ),
        pytest.param(
            f'f(metavar="MODEL", default="gpt-4o", help="{"A" * _N}")\n',
            1,
            id="capitals-in-a-help-text",
        ),
        pytest.param(
            f'f(metavar="MODEL", default="gpt-4o")  # {"A" * _N}\n',
            1,
            id="capitals-in-a-comment",
        ),
        pytest.param(
            f'f(\n  "{"A" * _N}",\n  metavar="MODEL", default="gpt-4o",\n)\n',
            3,
            id="capitals-on-another-line",
        ),
    ],
)
def test_a_long_line_beside_a_shown_word_is_checked_quickly(root, text, line, setting):
    (root / "llm.py").write_text(text, encoding="utf-8")

    _, _, took = checked(
        root, {"name": "gpt-4o", "setting": setting, "path": "llm.py", "line": line}
    )

    assert took < QUICK_SECONDS


@pytest.mark.parametrize(
    "written, model",
    [
        pytest.param(
            'llm = ChatOpenAI(model="gpt-4o", api_key=os.getenv("OPENAI_API_KEY"))',
            {"name": "gpt-4o"},
            id="a-name",
        ),
        pytest.param(
            'llm = ChatOpenAI(api_key=os.getenv("OPENAI_API_KEY", "sk-x"), model="gpt-4o")',
            {"name": "gpt-4o"},
            id="a-name-after-a-credentials-default",
        ),
        pytest.param(
            'llm = ChatOpenAI(model=os.getenv("OPENAI_MODEL", "gpt-4o"), api_key=os.getenv("OPENAI_API_KEY"))',
            {"name": "gpt-4o", "setting": "OPENAI_MODEL"},
            id="a-setting",
        ),
    ],
)
def test_a_model_on_a_line_that_also_reads_a_credential_is_kept(root, written, model):
    # Only a credential's own default is never the model: the model written beside it is.
    (root / "llm.py").write_text(f"import os\n{written}\n", encoding="utf-8")

    problems, contract, _ = checked(root, {**model, "path": "llm.py", "line": 2})

    assert problems == []
    assert contract.model.name == "gpt-4o"


def test_a_name_with_no_setting_saves_the_same_bytes_as_before(tmp_path, root):
    # A model read with no setting is stored as it was before the field existed: four keys, and
    # the document and its hash as dev builds them.
    from fi.alk.providers.agent import build_authored_agent

    contract = json.loads((FIXTURES / "chat_source.json").read_text(encoding="utf-8"))[
        "contract"
    ]
    contract["model"] = {
        "provider": "openai",
        "name": "gpt-4o",
        "path": "agent.py",
        "line": 9,
    }

    dumped = AgentContract.model_validate(contract).model_dump(mode="json")

    assert dumped["model"] == {
        "provider": "openai",
        "name": "gpt-4o",
        "path": "agent.py",
        "line": 9,
    }
    document = build_authored_agent(dumped)
    assert "model_source" not in document["extension"]
    assert document["setup_hash"] == (
        "sh1:ee1dbc1d68a917312a7c9f0db7c67ba51e8e7ca09b73bbe50b7b15e32b20f136"
    )


def test_a_setting_reaches_the_document_beside_the_contract(tmp_path, root):
    from fi.alk.providers.agent import build_authored_agent

    (root / "agent.py").write_text(
        f"import os\n{_READ_FROM_A_SETTING}\n", encoding="utf-8"
    )
    destination = tmp_path / "out"
    model = {
        "provider": "anthropic",
        "name": "vertex_ai/gemini-3.7-flash",
        "setting": "ANTHROPIC_MODEL",
        "path": "agent.py",
        "line": 2,
    }

    result = accept_contract(payload(model=model), destination, source_root=root)

    assert not result.get("is_error"), result
    document = build_authored_agent(
        AgentContract.model_validate(saved(destination)).model_dump(mode="json")
    )
    assert document["model"] == {
        "provider": "anthropic",
        "name": "vertex_ai/gemini-3.7-flash",
        "temperature": None,
        "max_tokens": None,
    }
    assert document["extension"]["model_source"] == {
        "setting": "ANTHROPIC_MODEL",
        "path": "agent.py",
        "line": 2,
    }
    assert document["schema_version"] == "1.0"


def test_a_crafted_line_of_lookups_does_not_hold_up_the_check(root):
    # Every lookup on the line is found, and each credential's is looked past for its default:
    # a few characters beside each, so the line costs about one pass.
    crafted = 'f(os.getenv("A_KEY", "y"), os.environ["B_MODEL"], ' * (MIB // 64)
    (root / "crafted.py").write_text(
        crafted + 'os.getenv("C_MODEL", "gpt-4o"))\n', encoding="utf-8"
    )

    problems, _, took = checked(
        root, {"name": "gpt-4o", "setting": "C_MODEL", "path": "crafted.py", "line": 1}
    )
    alone, _, took_alone = checked(
        root, {"name": "gpt-4o", "path": "crafted.py", "line": 1}
    )

    assert problems == []
    assert alone == [a_settings_default("gpt-4o", "C_MODEL", 1, "crafted.py")]
    assert took < QUICK_SECONDS
    assert took_alone < QUICK_SECONDS


def test_a_crafted_statement_of_open_brackets_does_not_hold_up_the_check(root):
    # A statement left open to the end of the file is read only so far.
    lines = ["MODEL = f(\n"] + ['    os.getenv("A_KEY", "y"), (\n'] * 20000
    (root / "crafted.py").write_text("".join(lines), encoding="utf-8")

    problems, _, took = checked(
        root, {"setting": "C_MODEL", "path": "crafted.py", "line": 1}
    )

    assert problems == [not_looked_up("C_MODEL", 1, "crafted.py")]
    assert took < QUICK_SECONDS


# Whether the prompt was copied whole is recorded by the save, and only by the save


_CALL = 'p.add("--m", metavar="OPENAI_MODEL", default="gpt-4o")'
# A file of exactly the largest size read with Python's parser, the call on its first line.
_FILLED = (
    _CALL
    + "\n"
    + "x = 1\n" * ((LARGEST_PARSED_MODULE - len(_CALL) - 1) // 6)
    + "#" * ((LARGEST_PARSED_MODULE - len(_CALL) - 1) % 6)
)
_ON_312 = sys.version_info >= (3, 12)


def _by_version(older, newer):
    """The answer before 3.12 and from it, where only 3.12's syntax holds the text."""
    return newer if _ON_312 else older


@pytest.mark.parametrize(
    "text, line, parses, expected",
    [
        pytest.param(
            'x(\n), o("--m", **dict(\n metavar="OPENAI_MODEL", default="gpt-4o"),\n envvar="OPENAI_MODEL")\n',
            3,
            True,
            LOOKED_UP,
            id="7-outer-call-on-a-closing-line",
        ),
        pytest.param(
            'x(\n), o("--m", **dict(\n metavar="OPENAI_MODEL", default="gpt-4o"),\n envvar="OTHER")\n',
            3,
            True,
            ONLY_SHOWN,
            id="7-control",
        ),
        pytest.param(
            'o("--m", e=base | {\n "k": f(metavar="OPENAI_MODEL", default="gpt-4o")},\n envvar="OPENAI_MODEL")\n',
            2,
            True,
            LOOKED_UP,
            id="8-a-dict-after-a-bar",
        ),
        pytest.param(
            'o("--m", e=base | {\n "k": f(metavar="OPENAI_MODEL", default="gpt-4o")},\n envvar="OTHER")\n',
            2,
            True,
            ONLY_SHOWN,
            id="8-control",
        ),
        pytest.param(
            'o("--m", **dict(metavar="OPENAI_MODEL", default="gpt-4o"),\n help="a \\\nb (",\n envvar="OPENAI_MODEL")\n',
            1,
            True,
            LOOKED_UP,
            id="9-continued-help-below",
        ),
        pytest.param(
            'o("--m", **dict(metavar="OPENAI_MODEL", default="gpt-4o"),\n help="""a\nb (""",\n envvar="OPENAI_MODEL")\n',
            1,
            True,
            LOOKED_UP,
            id="9-triple-quote-end-below",
        ),
        pytest.param(
            'o("--m", **dict(metavar="OPENAI_MODEL", default="gpt-4o"),\n flags=A &# (\n B,\n envvar="OPENAI_MODEL")\n',
            1,
            True,
            LOOKED_UP,
            id="9-ampersand-hash-below",
        ),
        pytest.param(
            'o("--m", **dict(metavar="OPENAI_MODEL", default="gpt-4o"),  # c (\r envvar="OPENAI_MODEL")\n',
            1,
            True,
            LOOKED_UP,
            id="9-lone-cr-below",
        ),
        pytest.param(
            'X = [\n f(metavar="OPENAI_MODEL", default="gpt-4o"),\n os.getenv("OPENAI_MODEL"),\n]\n',
            2,
            True,
            LOOKED_UP,
            id="9-a-list-for-the-outer-call",
        ),
        pytest.param(
            'X = {\n "a": f(metavar="OPENAI_MODEL", default="gpt-4o"),\n "b": os.getenv("OPENAI_MODEL"),\n}\n',
            2,
            True,
            LOOKED_UP,
            id="9-a-dict-for-the-outer-call",
        ),
        pytest.param(
            'o("--m", **dict(metavar="OPENAI_MODEL", default="gpt-4o"),\n help=f"{x[\'"\']} (",\n envvar="OPENAI_MODEL")\n',
            1,
            _ON_312,
            LOOKED_UP,
            id="9-f-string-quote-below",
        ),
        pytest.param(
            'p.add("--m", envvar="OPENAI_MODEL", flags=A &# x)\n  B,\n  **o(metavar="OPENAI_MODEL", default="gpt-4o"))\n',
            3,
            True,
            LOOKED_UP,
            id="10-ampersand-hash-above",
        ),
        pytest.param(
            'p.add("--m", envvar="OPENAI_MODEL", help=not\'#(\',\n  **o(metavar="OPENAI_MODEL", default="gpt-4o"))\n',
            2,
            True,
            LOOKED_UP,
            id="10-keyword-before-an-apostrophe-above",
        ),
        pytest.param(
            'p.add("--m", envvar="OPENAI_MODEL", help="""a\n(""",\n  **o(metavar="OPENAI_MODEL", default="gpt-4o"))\n',
            3,
            True,
            LOOKED_UP,
            id="10-triple-quote-end-above",
        ),
        pytest.param(
            'p.add("--m", envvar="OPENAI_MODEL", flags=A &# x\n  B,\n  **o(metavar="OPENAI_MODEL", default="gpt-4o"))\n',
            3,
            True,
            LOOKED_UP,
            id="11-no-bracket-in-the-text",
        ),
        pytest.param(
            'p.add("--m", envvar="OPENAI_MODEL",\n  **o(metavar="OPENAI_MODEL", default="gpt-4o"))\n',
            2,
            True,
            LOOKED_UP,
            id="11-word-straight-in-the-outer-call",
        ),
        pytest.param(
            b'# coding: gbk\np.add("--m", metavar="OPENAI_MODEL", default="gpt-4o", \x81}=1,\n  envvar="OPENAI_MODEL")\n',
            2,
            False,
            LOOKED_UP,
            id="12-gbk-bracket-byte",
        ),
        pytest.param(
            '# coding: utf-7\np.add("--m", metavar="OPENAI_MODEL", default="gpt-4o", help="+ACI-a)+ACI-",\n  envvar="OPENAI_MODEL")\n',
            2,
            True,
            LOOKED_UP,
            id="12-utf-7",
        ),
        pytest.param(
            b'# coding: shift_jis\n\x83\x82 = 1\np.add("--m", metavar="OPENAI_MODEL", default="gpt-4o")\n',
            3,
            False,
            LOOKED_UP,
            id="12-control-shift-jis",
        ),
        pytest.param(
            b'# coding: iso-2022-jp\nx = 1\np.add("--m", metavar="OPENAI_MODEL", default="gpt-4o")\n',
            3,
            True,
            LOOKED_UP,
            id="12-control-iso-2022-jp",
        ),
        pytest.param(
            'x = "a" or \'"""\'\n"""\np.add("--m", metavar="OPENAI_MODEL", default="gpt-4o")\n"""\n',
            3,
            True,
            "unnamed unread unread",
            id="13-docstring-above",
        ),
        pytest.param(
            'x = "\'\'\'"\np.add("--m", metavar="OPENAI_MODEL", default="gpt-4o")\ny = "\'\'\'"\n',
            2,
            True,
            ONLY_SHOWN,
            id="13-string-with-triple-quotes-above",
        ),
        pytest.param(
            'p.add("--m", metavar="OPENAI_MODEL", default="gpt-4o") )\n',
            1,
            False,
            LOOKED_UP,
            id="18-syntax-error-on-the-line",
        ),
        pytest.param(
            'x = (]\np.add("--m", metavar="OPENAI_MODEL", default="gpt-4o")\n',
            2,
            False,
            LOOKED_UP,
            id="18-syntax-error-above",
        ),
        pytest.param(
            'p.add("--m", metavar="OPENAI_MODEL", default="gpt-4o")\nx = (]\n',
            1,
            False,
            LOOKED_UP,
            id="18-syntax-error-below",
        ),
        pytest.param(
            _CALL + "\n" + "x = 1\n" * 500 + "x = (]\n",
            1,
            False,
            LOOKED_UP,
            id="18-syntax-error-500-lines-away",
        ),
        pytest.param(
            _CALL + "\n" + "x = 1\n" * 500 + "x = ()\n",
            1,
            True,
            ONLY_SHOWN,
            id="18-control",
        ),
        pytest.param(
            'p.add("--m", metavar="OPENAI_MODEL", default="gpt-4o")\nx = (\n',
            1,
            False,
            LOOKED_UP,
            id="19-last-bracket-never-closes",
        ),
        pytest.param(
            'p.add("--m", metavar="OPENAI_MODEL", default="gpt-4o")\nx = """\n',
            1,
            False,
            LOOKED_UP,
            id="19-triple-quote-never-closes",
        ),
        pytest.param(
            "p.add(\n" + '    "a",\n' * 20 + f"    {_BODY})\n",
            22,
            True,
            ONLY_SHOWN,
            id="20-opens-21-lines-above",
        ),
        pytest.param(
            f"p.add(\n    {_BODY},\n"
            + '    help="a",\n' * 20
            + '    envvar="OPENAI_MODEL")\n',
            2,
            True,
            LOOKED_UP,
            id="20-ends-21-lines-below-read",
        ),
        pytest.param(
            '    "a",\n    "a",\n    "a",\n    metavar="OPENAI_MODEL", default="gpt-4o")\n',
            4,
            False,
            LOOKED_UP,
            id="20-cut-without-its-start",
        ),
        pytest.param(
            _FILLED,
            1,
            True,
            ONLY_SHOWN,
            id="21-exactly-128-kb",
        ),
        pytest.param(
            _FILLED + "\n",
            1,
            True,
            LOOKED_UP,
            id="21-over-128-kb",
        ),
        pytest.param(
            "); " + _CALL + "\n",
            1,
            False,
            LOOKED_UP,
            id="18-an-unbalanced-bracket-before",
        ),
        pytest.param(
            '\ufeffp.add("--m", metavar="OPENAI_MODEL", default="gpt-4o")\n',
            1,
            False,
            LOOKED_UP,
            id="22-byte-order-mark",
        ),
        pytest.param(
            'p.add("--m", metavar="OPENAI_MODEL", default="gpt-4o")\n',
            1,
            True,
            ONLY_SHOWN,
            id="22-control",
        ),
        pytest.param(
            'print "x"\np.add("--m", metavar="OPENAI_MODEL", default="gpt-4o")\n',
            2,
            False,
            LOOKED_UP,
            id="23-python-2-print",
        ),
        pytest.param(
            'type X = int\np.add("--m", metavar="OPENAI_MODEL", default="gpt-4o")\n',
            2,
            _ON_312,
            _by_version(LOOKED_UP, ONLY_SHOWN),
            id="23-newer-python",
        ),
        pytest.param(
            '{% if name %}\np.add("--m", metavar="OPENAI_MODEL", default="gpt-4o")\n',
            2,
            False,
            LOOKED_UP,
            id="24-a-template",
        ),
        pytest.param(
            '%matplotlib inline\np.add("--m", metavar="OPENAI_MODEL", default="gpt-4o")\n',
            2,
            False,
            LOOKED_UP,
            id="24-an-ipython-line",
        ),
        pytest.param(
            'p.add("--m", metavar="OPENAI_MODEL", default="gpt-4o")\nx = "\x00"\n',
            1,
            False,
            LOOKED_UP,
            id="25-a-nul-byte",
        ),
        pytest.param(
            _CALL + "\nx = " + "(" * 10000 + "1" + ")" * 10000 + "\n",
            1,
            False,
            LOOKED_UP,
            id="25-10000-nested-brackets",
        ),
        pytest.param(
            _CALL + '\nx = "a' + "\u0301" * 5000 + '"\n',
            1,
            False,
            LOOKED_UP,
            id="25-combining-marks",
        ),
        pytest.param(
            'é = 1; p.add("--m", metavar="OPENAI_MODEL", default="gpt-4o")\n',
            1,
            True,
            ONLY_SHOWN,
            id="26-non-ascii-before",
        ),
        pytest.param(
            '𝑓 = 1; p.add("--m", metavar="OPENAI_MODEL", default="gpt-4o")\n',
            1,
            True,
            ONLY_SHOWN,
            id="26-four-byte-before",
        ),
        pytest.param(
            'p.add("--m",\tmetavar="OPENAI_MODEL", default="gpt-4o")\n',
            1,
            True,
            ONLY_SHOWN,
            id="26-a-tab",
        ),
        pytest.param(
            '\x0cp.add("--m", metavar="OPENAI_MODEL", default="gpt-4o")\n',
            1,
            True,
            ONLY_SHOWN,
            id="26-a-form-feed",
        ),
        pytest.param(
            "x = f\"{p.add('--m', metavar='OPENAI_MODEL', default='gpt-4o')}\"\n",
            1,
            True,
            ONLY_SHOWN,
            id="27-in-an-f-string-field",
        ),
        pytest.param(
            'x = f"{p.add(\'"\', metavar="OPENAI_MODEL", default="gpt-4o")}"  # "\n',
            1,
            _ON_312,
            LOOKED_UP,
            id="27-a-quote-in-the-field",
        ),
        pytest.param(
            'x = p.add(\'"\', metavar="OPENAI_MODEL", default="gpt-4o")  # "\n',
            1,
            True,
            ONLY_SHOWN,
            id="27-control",
        ),
        pytest.param(
            'p.add("--m", metavar="OPENAI_MODEL" "X", default="gpt-4o")\n',
            1,
            True,
            NOT_BESIDE,
            id="28-two-strings",
        ),
        pytest.param(
            'p.add("--m", metavar=b"OPENAI_MODEL", default="gpt-4o")\n',
            1,
            True,
            LOOKED_UP,
            id="28-bytes",
        ),
        pytest.param(
            'p.add("--m", metavar=("OPENAI_MODEL"\n "X"), default="gpt-4o")\n',
            1,
            True,
            NO_VALUE,
            id="28-a-string-over-two-lines",
        ),
        pytest.param(
            'x = f(metavar="OPENAI_MODEL", default="gpt-4o"); y = os.getenv("OPENAI_MODEL")\n',
            1,
            True,
            LOOKED_UP,
            id="29-two-statements-one-reads",
        ),
        pytest.param(
            '@click.option("--m", metavar="OPENAI_MODEL", default="gpt-4o")\ndef main(m):\n    return os.getenv("OPENAI_MODEL")\n',
            1,
            True,
            ONLY_SHOWN,
            id="30-read-in-the-body",
        ),
        pytest.param(
            '@click.option("--m", metavar="OPENAI_MODEL", default="gpt-4o")\n@click.option("--n", envvar="OPENAI_MODEL")\ndef main(m, n): ...\n',
            1,
            True,
            LOOKED_UP,
            id="30-read-in-a-second-decorator",
        ),
        pytest.param(
            '@click.option("--m", metavar="OPENAI_MODEL", default="gpt-4o")\ndef main(m, other=os.getenv("OPENAI_MODEL")): ...\n',
            1,
            True,
            LOOKED_UP,
            id="30-read-in-a-default-argument",
        ),
        pytest.param(
            '@click.option("--m", metavar="OPENAI_MODEL", default="gpt-4o")\ndef main(\n    m,\n    other=os.getenv("OPENAI_MODEL"),\n): ...\n',
            1,
            True,
            LOOKED_UP,
            id="30-read-in-a-parameter-on-a-later-line",
        ),
        pytest.param(
            '@click.option("--m", metavar="OPENAI_MODEL", default="gpt-4o")\ndef main(\n    m,\n    other=1,\n): ...\n',
            1,
            True,
            ONLY_SHOWN,
            id="30-later-line-control",
        ),
        pytest.param(
            'with a(\n    os.getenv("OPENAI_MODEL"),\n) as x, b(metavar="OPENAI_MODEL", default="gpt-4o"): ...\n',
            3,
            True,
            LOOKED_UP,
            id="30-with-item-over-lines",
        ),
        pytest.param(
            'with a(\n    1,\n) as x, b(metavar="OPENAI_MODEL", default="gpt-4o"): ...\n',
            3,
            True,
            ONLY_SHOWN,
            id="30-with-control",
        ),
        pytest.param(
            "OPTS = [\n"
            + "    1,\n" * 50
            + f'    f("--m", {_BODY}),\n'
            + "    2,\n" * 400
            + '    os.getenv("OPENAI_MODEL"),\n]\n',
            52,
            True,
            LOOKED_UP,
            id="31-read-400-lines-away-in-one-list",
        ),
        pytest.param(
            'p.add("--m", metavar=f"OPENAI_MODEL", default="gpt-4o")\n',
            1,
            True,
            LOOKED_UP,
            id="33-an-f-string-word",
        ),
        pytest.param(
            'p.add("--m", metavar=f"{x}OPENAI_MODEL", default="gpt-4o")\n',
            1,
            True,
            ONLY_SHOWN,
            id="33-an-f-string-field",
        ),
        pytest.param(
            'p.add("--m", metavar=("OPENAI_MODEL", "B"), default="gpt-4o")\n',
            1,
            True,
            NOT_BESIDE,
            id="34-a-tuple",
        ),
        pytest.param(
            'OPENAI_MODEL = 1\np.add("--m", metavar=OPENAI_MODEL, default="gpt-4o")\n',
            2,
            True,
            ONLY_SHOWN,
            id="34-a-name",
        ),
        pytest.param(
            '@click.option("--m", metavar="OPENAI_MODEL")\ndef main(m):\n    return f(default="gpt-4o")\n',
            3,
            True,
            ONLY_SHOWN,
            id="35-cited-in-the-body",
        ),
        pytest.param(
            'typer.Option[str]("--m", metavar="OPENAI_MODEL", default="gpt-4o")\n',
            1,
            True,
            ONLY_SHOWN,
            id="i-a-subscripted-callee",
        ),
        pytest.param(
            'g()("--m", metavar="OPENAI_MODEL", default="gpt-4o")\n',
            1,
            True,
            ONLY_SHOWN,
            id="i-a-called-callee",
        ),
        pytest.param(
            'optioné("--m", metavar="OPENAI_MODEL", default="gpt-4o")\n',
            1,
            True,
            ONLY_SHOWN,
            id="i-a-non-ascii-callee",
        ),
        pytest.param(
            'option𝑓("--m", metavar="OPENAI_MODEL", default="gpt-4o")\n',
            1,
            True,
            ONLY_SHOWN,
            id="i-a-four-byte-callee",
        ),
        pytest.param(
            "o" * 75 + f'("--m", {_BODY})\n',
            1,
            True,
            ONLY_SHOWN,
            id="i-a-long-callee",
        ),
        pytest.param(
            f"p.add(\n    {_BODY},\n" + '    help="a",\n' * 22 + ")\n",
            2,
            True,
            ONLY_SHOWN,
            id="ii-a-call-ending-past-20-lines",
        ),
        pytest.param(
            'x = (1), p.add(\n    metavar="OPENAI_MODEL", default="gpt-4o")\n',
            2,
            True,
            ONLY_SHOWN,
            id="iii-an-opening-line-closing-as-many",
        ),
        pytest.param(
            'x = [\n1], (2)\np.add(\n    metavar="OPENAI_MODEL", default="gpt-4o")\n',
            4,
            True,
            ONLY_SHOWN,
            id="iii-an-opening-line-closing-more",
        ),
        pytest.param(
            'x = 1 + \\\n    p.add(metavar="OPENAI_MODEL", default="gpt-4o")\n',
            2,
            True,
            ONLY_SHOWN,
            id="iii-a-backslash-above",
        ),
        pytest.param(
            'x = f"a", p.add(\n    metavar="OPENAI_MODEL", default="gpt-4o")\n',
            2,
            True,
            ONLY_SHOWN,
            id="iii-an-f-prefix-above",
        ),
        pytest.param(
            'p.add("-f",\n    metavar="OPENAI_MODEL", default="gpt-4o")\n',
            2,
            True,
            ONLY_SHOWN,
            id="iii-a-short-option-above",
        ),
        pytest.param(
            '# coding: latin-1\np.add("--m", metavar="OPENAI_MODEL", default="gpt-4o")\n',
            2,
            True,
            LOOKED_UP,
            id="r1-coding-latin-1",
        ),
        pytest.param(
            '# a comment\np.add("--m", metavar="OPENAI_MODEL", default="gpt-4o")\n',
            2,
            True,
            ONLY_SHOWN,
            id="r1-coding-latin-1-control",
        ),
        pytest.param(
            b'p.add("--m", metavar="OPENAI_MODEL", default="gpt-4o")  # \xff\n',
            1,
            True,
            LOOKED_UP,
            id="r1-undecodable-byte",
        ),
        pytest.param(
            b'p.add("--m", metavar="OPENAI_MODEL", default="gpt-4o")  # x\n',
            1,
            True,
            ONLY_SHOWN,
            id="r1-undecodable-byte-control",
        ),
        pytest.param(
            '# -*- coding: utf8 -*-\np.add("--m", metavar="OPENAI_MODEL", default="gpt-4o")\n',
            2,
            True,
            ONLY_SHOWN,
            id="r1-coding-utf8",
        ),
        pytest.param(
            '# coding=UTF8\np.add("--m", metavar="OPENAI_MODEL", default="gpt-4o")\n',
            2,
            True,
            ONLY_SHOWN,
            id="r1-coding-UTF8",
        ),
        pytest.param(
            '@click.command()\n@click.option("--model", metavar="OPENAI_MODEL", default="gpt-4o")\n@click.option("--n", envvar="OTHER")\ndef main(model, n): ...\n',
            2,
            True,
            ONLY_SHOWN,
            id="r1-decorated-control",
        ),
        pytest.param(
            'x = 1  # c\rp.add("--m", metavar="OPENAI_MODEL", default="gpt-4o")\nimport os;   metavar="OPENAI_MODEL"; m = os.getenv(metavar, "gpt-4o")\n',
            2,
            True,
            NOT_BESIDE,
            id="g-lone-cr",
        ),
        pytest.param(
            'x = 1  # c\r\np.add("--m", metavar="OPENAI_MODEL", default="gpt-4o")\nimport os;   metavar="OPENAI_MODEL"; m = os.getenv(metavar, "gpt-4o")\n',
            2,
            True,
            ONLY_SHOWN,
            id="g-lone-cr-control-on-the-call",
        ),
        pytest.param(
            'x = 1  # c\r\np.add("--m", metavar="OPENAI_MODEL", default="gpt-4o")\nimport os;   metavar="OPENAI_MODEL"; m = os.getenv(metavar, "gpt-4o")\n',
            3,
            True,
            NOT_BESIDE,
            id="g-lone-cr-control-on-the-reading",
        ),
        pytest.param(
            '# a\x0bb\np.add("--m", metavar="OPENAI_MODEL", default="gpt-4o")\n',
            2,
            True,
            ONLY_SHOWN,
            id="line-end-vt",
        ),
        pytest.param(
            '# a\x0cb\np.add("--m", metavar="OPENAI_MODEL", default="gpt-4o")\n',
            2,
            True,
            ONLY_SHOWN,
            id="line-end-ff",
        ),
        pytest.param(
            '# a\x1cb\np.add("--m", metavar="OPENAI_MODEL", default="gpt-4o")\n',
            2,
            True,
            ONLY_SHOWN,
            id="line-end-fs",
        ),
        pytest.param(
            '# a\x1db\np.add("--m", metavar="OPENAI_MODEL", default="gpt-4o")\n',
            2,
            True,
            ONLY_SHOWN,
            id="line-end-gs",
        ),
        pytest.param(
            '# a\x1eb\np.add("--m", metavar="OPENAI_MODEL", default="gpt-4o")\n',
            2,
            True,
            ONLY_SHOWN,
            id="line-end-rs",
        ),
        pytest.param(
            '# a\x85b\np.add("--m", metavar="OPENAI_MODEL", default="gpt-4o")\n',
            2,
            True,
            ONLY_SHOWN,
            id="line-end-nel",
        ),
        pytest.param(
            '# a\u2028b\np.add("--m", metavar="OPENAI_MODEL", default="gpt-4o")\n',
            2,
            True,
            ONLY_SHOWN,
            id="line-end-ls",
        ),
        pytest.param(
            '# a\u2029b\np.add("--m", metavar="OPENAI_MODEL", default="gpt-4o")\n',
            2,
            True,
            ONLY_SHOWN,
            id="line-end-ps",
        ),
        pytest.param(
            _CALL + "\nx = " + "a+" * 500 + "a\n",
            1,
            True,
            ONLY_SHOWN,
            id="depth-500",
        ),
        pytest.param(
            _CALL + "\nx = " + "a+" * 9000 + "a\n",
            1,
            _ON_312,
            _by_version(LOOKED_UP, ONLY_SHOWN),
            id="depth-9000",
        ),
        pytest.param(
            _CALL + "\nx = " + "a+" * 12000 + "a\n",
            1,
            False,
            LOOKED_UP,
            id="depth-12000",
        ),
    ],
)
def test_a_python_file_is_read_with_pythons_own_parser(
    root, text, line, parses, expected
):
    readable = text.decode("utf-8", "replace") if isinstance(text, bytes) else text

    assert (parsed(readable) is not None) == parses
    assert answers(root, text, "OPENAI_MODEL", line=line) == expected.split()


def _up_to_the_size(head, unit, tail=""):
    """``head``, then as many ``unit`` as keep the file within the size read, then ``tail``."""
    room = LARGEST_PARSED_MODULE - len((head + tail).encode())
    return head + unit * (room // len(unit.encode())) + tail


_DEEPEST = 9000 if _ON_312 else 500


@pytest.mark.parametrize(
    "text",
    [
        pytest.param(_up_to_the_size(_CALL + "\n", "f'{a}'\n"), id="formatted-lines"),
        pytest.param(
            _up_to_the_size(_CALL + "\nx = f'", "{a}", "'\n"), id="formatted-fields"
        ),
        pytest.param(_CALL + "\nx = " + "a+" * _DEEPEST + "a\n", id="deep"),
        pytest.param(
            _up_to_the_size(
                'p.add("--m", metavar="OPENAI_MODEL", default="gpt-4o", help=[',
                "AB, ",
                "])\n",
            ),
            id="names",
        ),
    ],
)
def test_a_large_python_file_at_the_size_read_is_checked_in_time(root, text):
    """Measured against the parse of the same text, as the next row is. No commit has been seen
    failing the ratio: it guards what the parse costs from growing in the check."""
    (root / "large.py").write_text(text, encoding="utf-8")
    model = {"name": "gpt-4o", "setting": "OPENAI_MODEL", "path": "large.py", "line": 1}

    parse = min(_took(lambda: parsed(text)) for _ in range(3))
    check = min(checked(root, model)[2] for _ in range(3))

    assert len(text.encode()) <= LARGEST_PARSED_MODULE
    # Read with the parser, not refused before it: the answer is the parse's.
    assert checked(root, model)[0] == [not_looked_up("OPENAI_MODEL", 1, "large.py")]
    assert check < 20 * parse


def test_a_line_of_shown_words_costs_about_what_its_parse_does(root):
    text = _up_to_the_size("import os\nx = [", 'f(metavar="É"), ', f" {_CALL}]\n")
    (root / "large.py").write_text(text, encoding="utf-8")
    model = {"name": "gpt-4o", "setting": "OPENAI_MODEL", "path": "large.py", "line": 2}

    parse = min(_took(lambda: parsed(text)) for _ in range(3))
    check = min(checked(root, model)[2] for _ in range(3))

    assert checked(root, model)[0] == [not_looked_up("OPENAI_MODEL", 2, "large.py")]
    assert check < 10 * parse


def _took(work):
    started = time.perf_counter()
    work()
    return time.perf_counter() - started


def test_a_save_parses_the_cited_python_file_once(tmp_path, root, monkeypatch):
    # In this process, so the parses can be counted; the model is checked twice in this save.
    (root / "llm.py").write_text(_CALL + "\n", encoding="utf-8")
    server = contract_tools(tmp_path / "out", source_root=root, save_checks="thread")
    tool = next(one for one in server.tools if one.name == "submit_contract")
    model = {**WITH_OPENAI, "path": "llm.py", "line": 1}

    def submit():
        return asyncio.run(
            tool.handler(payload(hard_constraints=["Be polite."], model=model))
        )

    assert submit().get("is_error")
    parses = []
    parse = model_citation.parsed
    monkeypatch.setattr(
        model_citation, "parsed", lambda text: parses.append(1) or parse(text)
    )
    submit()

    assert saved(tmp_path / "out").get("model") is None
    assert len(parses) == 1


def test_a_real_file_at_the_size_read_is_saved_in_time(tmp_path, root):
    source = Path(model_citation.__file__).read_text(encoding="utf-8")
    lines = source.split("\n")
    statements = [
        "\n".join(lines[node.lineno - 1 : node.end_lineno]) + "\n"
        for node in ast.parse(source).body
    ]
    text, index = _CALL + "\n", 0
    while (
        len((text + statements[index % len(statements)]).encode())
        <= LARGEST_PARSED_MODULE
    ):
        text += statements[index % len(statements)]
        index += 1

    model, told = submitted(tmp_path, root, text, ALONE)

    assert len(text.encode()) > LARGEST_PARSED_MODULE - 4096
    assert model == ("gpt-4o", "")
    assert len(told) == 1


def test_prompt_copied_is_recorded_only_when_the_save_copied_the_lines(tmp_path, root):
    lines = [{"path": "agent.py", "start_line": 1, "end_line": 2}]

    copied = tmp_path / "copied"
    first = submitter(copied, root)(
        payload(
            hard_constraints=["Never share a card number."],
            system_prompt_excerpt='AGENT = "pair"',
            system_prompt_from=lines,
        )
    )
    assert not first.get("is_error"), first
    assert saved(copied)["system_prompt_excerpt"] == 'AGENT = "pair"\nMODEL = "gpt-4o"'
    assert saved(copied)["system_prompt_copied"] is True

    # With no source the lines are kept as named and the quote stands, so nothing was copied,
    # whatever the reading claims.
    quoted = tmp_path / "quoted"
    second = accept_contract(
        payload(
            system_prompt_excerpt="You take orders ... for the cafe.",
            system_prompt_from=lines,
            system_prompt_copied=True,
        ),
        quoted,
    )
    assert not second.get("is_error"), second
    assert saved(quoted)["system_prompt_from"] == lines
    assert saved(quoted)["system_prompt_excerpt"] == "You take orders ... for the cafe."
    assert "system_prompt_copied" not in saved(quoted)


def test_lines_set_aside_are_not_recorded_as_copied(tmp_path, root):
    (root / "prompt.py").write_text('import os\nDB = "x"\n', encoding="utf-8")
    destination = tmp_path / "out"
    submit = submitter(destination, root)
    wrong = payload(
        hard_constraints=["Be polite."],
        system_prompt_excerpt="You are pair, a helpful assistant.",
        system_prompt_from=[{"path": "prompt.py", "start_line": 1, "end_line": 2}],
    )

    assert submit(wrong).get("is_error")
    second = submit(wrong)

    assert not second.get("is_error"), second
    assert (
        saved(destination)["system_prompt_excerpt"]
        == "You are pair, a helpful assistant."
    )
    assert "system_prompt_copied" not in saved(destination)


# A provider's own definition is the agent's whole prompt where code can take every text of it


_VAPI_SYSTEM = [
    {"role": "system", "content": "You are Ava, the clinic's receptionist."},
    {"role": "assistant", "content": "Hello, this is Ava."},
    {"role": "system", "content": "Never give medical advice."},
]


@pytest.mark.parametrize(
    ("profile", "whole"),
    [
        ({"provider": "phone", "system_prompt": "Take bookings."}, "Take bookings."),
        ({"provider": "livekit", "system_prompt": "Take bookings."}, "Take bookings."),
        (
            {
                "provider": "retell",
                "response_engine_type": "retell-llm",
                "general_prompt": "Take bookings.",
                "states": None,
                "prompt_check": "unchanged",
            },
            "Take bookings.",
        ),
        (
            {
                "provider": "retell",
                "response_engine_type": "retell-llm",
                "general_prompt": "Take bookings.",
                "states": [],
                "prompt_check": "unchanged",
            },
            "Take bookings.",
        ),
        # Every system message, in order; a seeded assistant line is not an instruction.
        (
            {
                "provider": "vapi",
                "model": {"messages": _VAPI_SYSTEM},
                "prompt_check": "unchanged",
            },
            "You are Ava, the clinic's receptionist.\n\nNever give medical advice.",
        ),
        # A fetched profile its sanitizer changed, or one with no record of the check.
        (
            {
                "provider": "retell",
                "response_engine_type": "retell-llm",
                "general_prompt": "Take bookings.",
                "prompt_check": "changed",
            },
            None,
        ),
        (
            {
                "provider": "retell",
                "response_engine_type": "retell-llm",
                "general_prompt": "Take bookings.",
            },
            None,
        ),
        ({"provider": "vapi", "model": {"messages": _VAPI_SYSTEM}}, None),
        # A general prompt beside states is only a part of what the agent is told.
        (
            {
                "provider": "retell",
                "response_engine_type": "retell-llm",
                "general_prompt": "Take bookings.",
                "states": [{"name": "greet", "state_prompt": "Say hello."}],
            },
            None,
        ),
        (
            {
                "provider": "retell",
                "response_engine_type": "conversation-flow",
                "conversation_flow": {"nodes": []},
            },
            None,
        ),
        # A flow is not one prompt, whatever else the definition carries.
        (
            {
                "provider": "retell",
                "response_engine_type": "conversation-flow",
                "general_prompt": "Take bookings.",
                "conversation_flow": {"nodes": []},
            },
            None,
        ),
        # A system message whose text can't be taken whole.
        (
            {
                "provider": "vapi",
                "model": {
                    "messages": [
                        {"role": "system", "content": "You are Ava."},
                        {
                            "role": "system",
                            "content": [{"type": "text", "text": "More."}],
                        },
                    ]
                },
            },
            None,
        ),
        (
            {
                "provider": "vapi",
                "model": {"messages": [{"role": "user", "content": "Hi"}]},
            },
            None,
        ),
        ({"provider": "vapi", "model": None}, None),
        ({"provider": "phone", "system_prompt": "  \n"}, None),
        ({"provider": "bland", "system_prompt": "Take bookings."}, None),
        ({}, None),
    ],
)
def test_the_whole_prompt_is_taken_only_where_code_takes_every_text(profile, whole):
    from fi.alk.harness.provider_import import whole_prompt

    assert whole_prompt(profile) == whole


@pytest.mark.parametrize("provider", ["retell", "vapi"])
def test_a_fetched_profile_with_no_record_of_its_check_is_not_taken(provider):
    from fi.alk.harness.provider_import import whole_prompt

    def profile(**record):
        text = "You are Ava. Always confirm the date."
        if provider == "retell":
            return {
                "provider": "retell",
                "response_engine_type": "retell-llm",
                "general_prompt": text,
                **record,
            }
        return {
            "provider": "vapi",
            "model": {"messages": [{"role": "system", "content": text}]},
            **record,
        }

    # A profile cached before the fetch recorded its check can't be told from one the
    # sanitizer cut, so its prompt is not taken as whole.
    assert whole_prompt(profile()) is None
    assert whole_prompt(profile(prompt_check="unchanged")) == (
        "You are Ava. Always confirm the date."
    )


@pytest.mark.parametrize(
    "prompt",
    [
        # An address with no host is rewritten to one that no longer reads as an address.
        "https://@/kb?x=1\nYou are Ava. Always confirm.",
        "http://user@/kb#top\nYou are Ava.",
        "https://acme.example/kb?x=1\nYou are Ava.",
    ],
)
def test_a_fetched_prompt_the_sanitizer_changed_is_not_taken(prompt):
    from fi.alk.harness.provider_import import inspect_provider_target, whole_prompt

    profile = inspect_provider_target(
        "retell",
        source_target_id="agent-1",
        api_key="retell-secret",
        request=_retell_answering(prompt),
    )

    assert profile["general_prompt"] != prompt
    assert profile["prompt_check"] == "changed"
    assert whole_prompt(profile) is None


@pytest.mark.parametrize("provider", ["retell", "vapi"])
@pytest.mark.parametrize(
    "link",
    [
        "https://acme.example/kb?x=1",
        "https://acme.example/kb#top",
    ],
)
def test_a_fetched_prompt_with_an_inline_link_query_or_fragment_is_cleaned_and_not_taken(
    provider, link
):
    from fi.alk.harness.provider_import import inspect_provider_target, whole_prompt

    prompt = f"You are Ava. See {link} for more."
    request = (
        _retell_answering(prompt) if provider == "retell" else _vapi_answering([prompt])
    )
    profile = inspect_provider_target(
        provider,
        source_target_id="agent-1",
        api_key="provider-secret",
        request=request,
    )

    cleaned = (
        profile["general_prompt"]
        if provider == "retell"
        else profile["model"]["messages"][0]["content"]
    )
    assert cleaned == "You are Ava. See https://acme.example/kb for more."
    assert profile["prompt_check"] == "changed"
    assert whole_prompt(profile) is None


@pytest.mark.parametrize("provider", ["retell", "vapi"])
def test_a_fetched_prompt_the_sanitizer_left_alone_is_taken(provider):
    from fi.alk.harness.provider_import import inspect_provider_target, whole_prompt

    prompt = "You are Ava. See https://acme.example/kb for more."
    request = (
        _retell_answering(prompt) if provider == "retell" else _vapi_answering([prompt])
    )
    profile = inspect_provider_target(
        provider,
        source_target_id="agent-1",
        api_key="provider-secret",
        request=request,
    )

    assert profile["prompt_check"] == "unchanged"
    assert whole_prompt(profile) == prompt


def _retell_answering(prompt: str):
    def request(method, url, api_key, body):
        if "get-agent" in url:
            return {
                "agent_name": "Ava",
                "response_engine": {"type": "retell-llm", "llm_id": "llm-1"},
            }
        return {"general_prompt": prompt, "general_tools": []}

    return request


def test_the_copy_limit_is_counted_in_bytes():
    from fi.alk.harness.provider_import import whole_prompt

    # Fewer characters than the limit, more bytes.
    text = "é" * (512 * 1024 + 1)
    assert len(text) < 1024 * 1024 < len(text.encode("utf-8"))
    assert whole_prompt({"provider": "phone", "system_prompt": text}) is None


def test_every_vapi_system_message_is_checked_when_fetched():
    from fi.alk.harness.provider_import import inspect_provider_target, whole_prompt

    def fetched(later):
        return inspect_provider_target(
            "vapi",
            source_target_id="assistant-1",
            api_key="vapi-secret",
            request=_vapi_answering(["You are Ava.", later]),
        )

    # Only the later message is one the sanitizer rewrites.
    changed = fetched("https://acme.example/kb?x=1\nRead this first.")
    assert changed["model"]["messages"][0]["content"] == "You are Ava."
    assert changed["prompt_check"] == "changed"
    assert whole_prompt(changed) is None

    intact = fetched("Read this first.")
    assert intact["prompt_check"] == "unchanged"
    assert whole_prompt(intact) == "You are Ava.\n\nRead this first."


def _vapi_answering(system: list[str]):
    def request(method, url, api_key, body):
        return {
            "name": "Ava",
            "model": {
                "provider": "openai",
                "model": "gpt-4.1-mini",
                "messages": [{"role": "system", "content": text} for text in system],
            },
        }

    return request


def test_the_copy_limit_is_checked_before_the_prompt_is_built():
    import tracemalloc

    from fi.alk.harness.provider_import import whole_prompt

    # Two system messages, each within the limit, together four times over it.
    half = "a" * (2 * 1024 * 1024)
    profile = {
        "provider": "vapi",
        "model": {
            "messages": [
                {"role": "system", "content": half},
                {"role": "system", "content": half[:-1] + "b"},
            ]
        },
        "prompt_check": "unchanged",
    }
    tracemalloc.start()
    try:
        assert whole_prompt(profile) is None
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    # Neither joined nor encoded: far less than one message's size is ever held.
    assert peak < 256 * 1024


@pytest.mark.parametrize("provider", ["phone", "livekit"])
def test_a_prompt_the_user_gave_is_taken_even_when_it_begins_with_an_address(provider):
    from fi.alk.harness.provider_import import whole_prompt

    # Never sanitized, so never cut.
    text = "https://acme.example/kb?x=1\nYou are Ava."
    assert whole_prompt({"provider": provider, "system_prompt": text}) == text


def test_a_prompt_the_copy_would_cut_is_not_taken():
    from fi.alk.harness.provider_import import whole_prompt

    at_limit = "a" * (1024 * 1024)
    assert whole_prompt({"provider": "phone", "system_prompt": at_limit}) == at_limit
    assert whole_prompt({"provider": "phone", "system_prompt": at_limit + "a"}) is None


def provider_submitter(
    destination: Path, profile: dict, source_root: Path | None = None
):
    server = contract_tools(
        destination, source_root=source_root, provider_profile=profile
    )
    tool = next(one for one in server.tools if one.name == "submit_contract")
    return lambda arguments: asyncio.run(tool.handler(dict(arguments)))


_PHONE = {
    "provider": "phone",
    "modality": "voice",
    "system_prompt": "Take bookings. Be brief.",
}


def test_the_save_copies_a_providers_whole_prompt_and_names_no_repository_lines(
    tmp_path, root
):
    destination = tmp_path / "out"
    result = provider_submitter(destination, _PHONE, root)(
        payload(
            hard_constraints=["Be brief."],
            system_prompt_excerpt="Take bookings ...",
            # Repository lines can't be what ran: the profile is the source.
            system_prompt_from=[{"path": "agent.py", "start_line": 1, "end_line": 2}],
        )
    )

    assert not result.get("is_error"), result
    assert saved(destination)["system_prompt_excerpt"] == "Take bookings. Be brief."
    assert saved(destination)["system_prompt_copied"] is True
    assert saved(destination)["system_prompt_from"] == []


def test_the_save_copies_a_source_free_providers_whole_prompt(tmp_path):
    destination = tmp_path / "out"
    result = provider_submitter(destination, _PHONE)(
        payload(system_prompt_excerpt="Take bookings ...")
    )

    assert not result.get("is_error"), result
    assert saved(destination)["system_prompt_excerpt"] == "Take bookings. Be brief."
    assert saved(destination)["system_prompt_copied"] is True


def test_a_profile_with_no_whole_prompt_marks_nothing_and_uses_no_repository_lines(
    tmp_path, root
):
    staged = {
        "provider": "retell",
        "response_engine_type": "retell-llm",
        "general_prompt": "Take bookings.",
        "states": [{"name": "greet", "state_prompt": "Say hello."}],
    }
    destination = tmp_path / "out"
    result = provider_submitter(destination, staged, root)(
        payload(
            hard_constraints=["Be brief."],
            system_prompt_excerpt="Take bookings ...",
            system_prompt_from=[{"path": "agent.py", "start_line": 1, "end_line": 2}],
            system_prompt_copied=True,
        )
    )

    assert not result.get("is_error"), result
    # No fallback: the reading's quote stands, and nothing is marked whole.
    assert saved(destination)["system_prompt_excerpt"] == "Take bookings ..."
    assert "system_prompt_copied" not in saved(destination)
    assert saved(destination)["system_prompt_from"] == []


def test_a_copied_profile_prompt_names_no_repository_lines_whatever_the_contract_held():
    from fi.alk.harness.tools import _provider_prompt_copied

    lines = [{"path": "agent.py", "start_line": 1, "end_line": 2}]
    contract = AgentContract(
        agent="pair",
        system_prompt_excerpt="Take bookings ...",
        system_prompt_from=lines,
        unconfirmed_prompt_from=lines,
    )

    copied = _provider_prompt_copied(contract, "Take bookings. Be brief.")
    assert copied.system_prompt_excerpt == "Take bookings. Be brief."
    assert copied.system_prompt_copied is True
    assert copied.system_prompt_from == [] and copied.unconfirmed_prompt_from == []
    # No whole prompt: the contract is left as it was checked.
    assert _provider_prompt_copied(contract, None) is contract


def _stage_submitter(source, destination: Path):
    from fi.alk.harness.understand import CONTRACT_SERVER, open_stage

    stage, _ = open_stage(source, out=destination)
    server = stage.spec.servers[CONTRACT_SERVER]
    tool = next(one for one in server.tools if one.name == "submit_contract")
    return lambda arguments: asyncio.run(tool.handler(dict(arguments)))


def test_a_reading_of_a_source_free_provider_saves_its_whole_prompt(
    tmp_path, monkeypatch
):
    from fi.alk.harness.sources import resolve
    from fi.alk.harness.understand import PROVIDER_IMPORT_PROFILE_PATH_ENV

    monkeypatch.delenv(PROVIDER_IMPORT_PROFILE_PATH_ENV, raising=False)
    destination = tmp_path / "out"
    source = resolve("provider", name="pair", profile=_PHONE, scratch=str(tmp_path))
    result = _stage_submitter(source, destination)(
        payload(
            hard_constraints=["Be brief."], system_prompt_excerpt="Take bookings ..."
        )
    )

    assert not result.get("is_error"), result
    assert saved(destination)["system_prompt_excerpt"] == "Take bookings. Be brief."
    assert saved(destination)["system_prompt_copied"] is True


def test_a_reading_beside_a_named_profile_saves_its_whole_prompt_not_the_lines(
    tmp_path, root, monkeypatch
):
    from fi.alk.harness.sources import resolve
    from fi.alk.harness.understand import PROVIDER_IMPORT_PROFILE_PATH_ENV

    named = tmp_path / "provider-import-profile.json"
    named.write_text(json.dumps(_PHONE), encoding="utf-8")
    monkeypatch.setenv(PROVIDER_IMPORT_PROFILE_PATH_ENV, str(named))
    destination = tmp_path / "out"
    result = _stage_submitter(
        resolve("repo", name="pair", root=str(root)), destination
    )(
        payload(
            hard_constraints=["Be brief."],
            system_prompt_excerpt="Take bookings ...",
            system_prompt_from=[{"path": "agent.py", "start_line": 1, "end_line": 2}],
        )
    )

    assert not result.get("is_error"), result
    assert saved(destination)["system_prompt_excerpt"] == "Take bookings. Be brief."
    assert saved(destination)["system_prompt_copied"] is True
    assert saved(destination)["system_prompt_from"] == []


_STAGED = {
    "provider": "retell",
    "response_engine_type": "retell-llm",
    "general_prompt": "Take bookings.",
    "states": [{"name": "greet", "state_prompt": "Say hello."}],
}


def test_a_reading_under_a_profile_with_no_whole_prompt_is_asked_once_from_the_definition(
    tmp_path, root
):
    destination = tmp_path / "out"
    submit = provider_submitter(destination, _STAGED, root)
    # Lines alone, which can't be the prompt here, and no rules.
    bare = payload(
        system_prompt_from=[{"path": "agent.py", "start_line": 1, "end_line": 2}]
    )

    first = submit(bare)
    assert first.get("is_error")
    said = text_of(first)
    assert PROMPT_ASK_FROM_DEFINITION in said
    # Not the repository's wording: its lines are not the prompt here.
    assert PROMPT_ASK_FROM_SOURCE not in said and "system_prompt_from" not in said

    second = submit(bare)
    assert not second.get("is_error"), second
    assert saved(destination)["system_prompt_from"] == []


def test_a_prompt_that_cannot_be_encoded_is_not_whole_and_the_reading_is_asked_for_one(
    tmp_path, root
):
    from fi.alk.harness.provider_import import whole_prompt

    # A lone surrogate is valid JSON (\ud800) that a fetched prompt can carry; it has no UTF-8 form.
    broken = {**_PHONE, "system_prompt": "Take bookings.\ud800 Be brief."}
    assert whole_prompt(broken) is None

    destination = tmp_path / "out"
    submit = provider_submitter(destination, broken, root)
    bare = payload(
        system_prompt_from=[{"path": "agent.py", "start_line": 1, "end_line": 2}]
    )
    first = submit(bare)
    assert first.get("is_error")
    assert PROMPT_ASK_FROM_DEFINITION in text_of(first)
    assert not submit(bare).get("is_error")
    assert "system_prompt_copied" not in saved(destination)


def test_a_reading_under_a_profile_with_a_whole_prompt_is_not_asked_for_one(
    tmp_path, root
):
    destination = tmp_path / "out"
    result = provider_submitter(destination, _PHONE, root)(payload())

    assert not result.get("is_error"), result
    assert saved(destination)["system_prompt_excerpt"] == "Take bookings. Be brief."


@pytest.mark.parametrize(
    "alias", ["rules", "constraints", "policies", "policy", "guardrails"]
)
def test_rules_under_any_name_save_on_the_first_call(tmp_path, root, alias):
    destination = tmp_path / "out"
    result = provider_submitter(destination, _STAGED, root)(
        payload(**{alias: ["Never book past 9pm."]})
    )

    assert not result.get("is_error"), result
    assert saved(destination)["hard_constraints"] == ["Never book past 9pm."]


@pytest.mark.parametrize("alias", ["hard_constraints", "rules", "policy"])
@pytest.mark.parametrize(
    "blank", [[""], ["  ", ""], "  "], ids=["empty", "spaces", "string"]
)
def test_blank_rules_under_any_name_are_asked_for(tmp_path, root, alias, blank):
    destination = tmp_path / "out"
    first = provider_submitter(destination, _STAGED, root)(payload(**{alias: blank}))

    assert first.get("is_error"), first
    assert PROMPT_ASK_FROM_DEFINITION in text_of(first)


@pytest.mark.parametrize("profile", [None, _STAGED])
def test_a_null_conversational_flag_is_asked_like_an_omitted_one(
    tmp_path, root, profile
):
    destination = tmp_path / "out"
    submit = (
        submitter(destination, root)
        if profile is None
        else provider_submitter(destination, profile, root)
    )

    first = submit(payload(conversational=None))
    assert first.get("is_error"), first
    assert (
        PROMPT_ASK_FROM_SOURCE if profile is None else PROMPT_ASK_FROM_DEFINITION
    ) in text_of(first)

    second = submit(payload(conversational=None))
    assert not second.get("is_error"), second
    # The contract's own default, which the ask now follows.
    assert saved(destination)["conversational"] is True


@pytest.mark.parametrize("flag", [False, "false", "no", "0", "off"])
def test_an_explicitly_not_conversational_agent_is_not_asked(tmp_path, root, flag):
    destination = tmp_path / "out"
    result = provider_submitter(destination, _STAGED, root)(
        payload(conversational=flag)
    )

    assert not result.get("is_error"), result
    # As the contract reads the flag.
    assert saved(destination)["conversational"] is False


def test_a_named_profile_that_could_not_be_read_is_not_said_to_have_been_shown(
    tmp_path, root
):
    destination = tmp_path / "out"
    # The build named a profile, but it couldn't be read: in force, empty, never shown.
    first = provider_submitter(destination, {}, root)(payload())

    assert first.get("is_error"), first
    said = text_of(first)
    assert PROMPT_ASK_UNREADABLE_DEFINITION in said
    assert PROMPT_ASK_FROM_DEFINITION not in said
    # Its repository lines are not the prompt either.
    assert PROMPT_ASK_FROM_SOURCE not in said and "system_prompt_from" not in said


def test_the_providers_whole_prompt_is_taken_once_for_a_stage(
    tmp_path, root, monkeypatch
):
    from fi.alk.harness import provider_import

    calls = []
    real = provider_import.whole_prompt

    def counted(profile):
        calls.append(profile)
        return real(profile)

    monkeypatch.setattr(provider_import, "whole_prompt", counted)
    destination = tmp_path / "out"
    submit = provider_submitter(destination, _PHONE, root)
    # Two saves in one stage: the prompt is taken when the stage opens, not at each save.
    assert not submit(payload(hard_constraints=["Be brief."])).get("is_error")
    assert not submit(payload(hard_constraints=["Be brief.", "Confirm the time."])).get(
        "is_error"
    )

    assert saved(destination)["system_prompt_copied"] is True
    assert saved(destination)["hard_constraints"] == ["Be brief.", "Confirm the time."]
    assert len(calls) == 1


def test_the_profile_in_force_is_the_sources_own_or_the_one_the_build_named(
    tmp_path, monkeypatch
):
    from fi.alk.harness.sources import ProviderSource, RepoSource
    from fi.alk.harness.understand import (
        PROVIDER_IMPORT_PROFILE_PATH_ENV,
        profile_in_force,
    )

    monkeypatch.delenv(PROVIDER_IMPORT_PROFILE_PATH_ENV, raising=False)
    repo = RepoSource(name="pair", root=tmp_path)
    assert profile_in_force(repo) is None
    assert profile_in_force(ProviderSource(name="pair", profile=_PHONE)) == _PHONE

    named = tmp_path / "provider-import-profile.json"
    named.write_text(json.dumps(_PHONE), encoding="utf-8")
    monkeypatch.setenv(PROVIDER_IMPORT_PROFILE_PATH_ENV, str(named))
    assert profile_in_force(repo) == _PHONE
    # A source-free provider's own definition is the one the reading is shown.
    other = {"provider": "livekit", "system_prompt": "Other."}
    assert profile_in_force(ProviderSource(name="pair", profile=other)) == other

    # A profile the build named but that can't be read is still in force: no fallback to
    # repository lines, and nothing to take whole.
    for broken in ("not json", "[1, 2]"):
        named.write_text(broken, encoding="utf-8")
        assert profile_in_force(repo) == {}
    named.unlink()
    assert profile_in_force(repo) == {}


def test_a_contract_not_copied_dumps_without_the_record():
    assert "system_prompt_copied" not in AgentContract(agent="pair").model_dump()
    assert (
        AgentContract(agent="pair", system_prompt_copied=True).model_dump()[
            "system_prompt_copied"
        ]
        is True
    )


# A value passed beside the model, a constant and a write are not lookups


@pytest.mark.parametrize(
    "file, written",
    [
        pytest.param(
            "llm.py", 'client = make_client(api_key, "gpt-4o")', id="key-then-model"
        ),
        pytest.param(
            "llm.ts",
            'const client = new Client(apiKey, "gpt-4o");',
            id="ts-key-then-model",
        ),
        pytest.param(
            "llm.py", 'llm = OpenAILike(base_url, "gpt-4o")', id="url-then-model"
        ),
        pytest.param(
            "llm.py",
            'answer = call_llm(token, "gpt-4o", prompt)',
            id="token-then-model",
        ),
        pytest.param("llm.py", 'n = count(tokens, "gpt-4o")', id="tokens-then-model"),
        pytest.param("llm.go", 'os.Setenv("LLM_MODEL", "gpt-4o")', id="go-setenv"),
        pytest.param("llm.c", 'setenv("LLM_MODEL", "gpt-4o", 1);', id="c-setenv"),
        pytest.param("llm.py", 'os.putenv("LLM_MODEL", "gpt-4o")', id="putenv"),
        pytest.param(
            "llm.py", 'set_key(".env", "LLM_MODEL", "gpt-4o")', id="dotenv-set-key"
        ),
        pytest.param(
            "llm.py",
            'dotenv.set_key(env_path, "LLM_MODEL", "gpt-4o")',
            id="dotenv-set-key-path",
        ),
    ],
)
def test_a_model_passed_after_another_value_is_kept_as_the_model(root, file, written):
    (root / file).write_text(f"{written}\n", encoding="utf-8")

    problems, contract, _ = checked(root, {"name": "gpt-4o", "path": file, "line": 1})

    assert problems == []
    assert (contract.model.name, contract.model.setting) == ("gpt-4o", "")


def test_a_model_passed_after_a_credential_is_saved_on_the_first_submit(tmp_path, root):
    (root / "agent.py").write_text(
        'client = make_client(api_key, "gpt-4o")\n', encoding="utf-8"
    )
    destination = tmp_path / "out"

    result = submitter(destination, root)(
        payload(
            hard_constraints=["Be polite."],
            model={"name": "gpt-4o", "path": "agent.py", "line": 1},
        )
    )

    assert not result.get("is_error"), result
    assert saved(destination)["model"]["name"] == "gpt-4o"


def test_a_model_given_to_an_alias_is_asked_about_as_a_setting(root):
    # Accepted: a quoted model-worded name followed by the model reads like a lookup and
    # its default, so the reader is asked once whether it is a setting.
    (root / "llm.py").write_text(
        'register_alias("FAST_MODEL", "gpt-4o-mini")\n', encoding="utf-8"
    )

    problems, _, _ = checked(root, {"name": "gpt-4o-mini", "path": "llm.py", "line": 1})

    assert problems == [a_settings_default("gpt-4o-mini", "FAST_MODEL", 1, "llm.py")]


def test_a_constant_passed_to_a_call_is_not_the_setting(root):
    (root / "llm.py").write_text(
        'GEMINI_MODEL = "gemini-1.5-pro"\nllm = genai.GenerativeModel(GEMINI_MODEL)\n',
        encoding="utf-8",
    )

    problems, _, _ = checked(
        root, {"setting": "GEMINI_MODEL", "path": "llm.py", "line": 2}
    )

    assert problems == [not_looked_up("GEMINI_MODEL", 2, "llm.py")]


def test_a_setting_held_in_a_constant_is_cited_where_its_name_is_written(root):
    (root / "llm.py").write_text(
        'MODEL_VAR = "OPENAI_MODEL"\nMODEL = os.environ.get(MODEL_VAR, "gpt-4o")\n',
        encoding="utf-8",
    )

    constant, _, _ = checked(
        root, {"setting": "MODEL_VAR", "path": "llm.py", "line": 2}
    )
    variable_at_the_call, _, _ = checked(
        root, {"setting": "OPENAI_MODEL", "path": "llm.py", "line": 2}
    )
    variable_where_named, contract, _ = checked(
        root, {"setting": "OPENAI_MODEL", "path": "llm.py", "line": 1}
    )

    assert constant == [not_looked_up("MODEL_VAR", 2, "llm.py")]
    assert variable_at_the_call
    assert variable_where_named == []
    assert contract.model.setting == "OPENAI_MODEL"


# A setting beside the model in a wrapped call


WRAPPED = (
    'llm = ChatOpenAI(\n    model="gpt-4o",\n    timeout=os.getenv("LLM_TIMEOUT"),\n)\n'
)


@pytest.mark.parametrize("target", ["llm", "model"])
def test_a_setting_beside_the_model_in_a_wrapped_call_is_dropped_with_it(
    tmp_path, root, target
):
    (root / "agent.py").write_text(
        target + WRAPPED.removeprefix("llm"), encoding="utf-8"
    )
    destination = tmp_path / "out"
    submit = submitter(destination, root)
    beside = payload(
        hard_constraints=["Be polite."],
        model={
            "setting": "LLM_TIMEOUT",
            "name": "gpt-4o",
            "path": "agent.py",
            "line": 1,
        },
    )

    assert submit(beside).get("is_error")
    second = submit(beside)

    assert not second.get("is_error"), second
    assert saved(destination).get("model") is None


@pytest.mark.parametrize(
    ("written", "cited", "where"),
    [
        pytest.param(
            "agent = Agent(\n"
            '    model="gpt-4o-mini",\n'
            "    llm=LLM(\n"
            '        os.getenv("LLM_MODEL", "gpt-4o"),\n'
            "    ),\n"
            ")\n",
            4,
            2,
            id="wrapped",
        ),
        pytest.param(
            'model = os.getenv("LLM_MODEL", "gpt-4o"); llm = LLM("gpt-4o-mini", model=model)\n'
            'agent = Agent(model="gpt-4o-mini", llm=LLM(os.getenv("LLM_MODEL", "gpt-4o")))\n',
            2,
            2,
            id="one-line",
        ),
    ],
)
def test_a_refusal_beside_the_model_names_the_line_it_is_written_on(
    root, written, cited, where
):
    (root / "agent.py").write_text(written, encoding="utf-8")

    problems, _, _ = checked(
        root, {"setting": "LLM_MODEL", "path": "agent.py", "line": cited}
    )

    assert problems == [read_beside_the_model("LLM_MODEL", cited, "agent.py", where)]


def test_a_name_refused_twice_from_another_statement_on_the_line_keeps_the_setting(
    tmp_path, root
):
    # nova-3 is written after the ;, in another statement: it is not beside the setting, so the
    # setting is kept without the name, as it is when the statements are on two lines.
    (root / "agent.py").write_text(
        'model = os.getenv("LLM_MODEL", "gpt-4o"); stt = STT(model="nova-3")\n',
        encoding="utf-8",
    )
    destination = tmp_path / "out"
    submit = submitter(destination, root)
    wrong = payload(
        hard_constraints=["Be polite."],
        model={"setting": "LLM_MODEL", "name": "nova-3", "path": "agent.py", "line": 1},
    )

    assert submit(wrong).get("is_error")
    second = submit(wrong)

    assert not second.get("is_error"), second
    model = saved(destination).get("model")
    assert (model["name"], model["setting"]) == ("", "LLM_MODEL")


@pytest.mark.parametrize(
    "written",
    [
        pytest.param(
            'llm = ChatOpenAI(model="gpt-4o", timeout=os.getenv("LLM_TIMEOUT"))\n',
            id="one-line",
        ),
        pytest.param(WRAPPED, id="wrapped"),
        pytest.param(
            'CONFIG = {"model": "gpt-4o", "timeout": os.getenv("LLM_TIMEOUT")}\n',
            id="a-dict-key",
        ),
    ],
)
def test_a_setting_given_alone_beside_a_written_model_is_refused(root, written):
    (root / "agent.py").write_text(written, encoding="utf-8")

    problems, _, _ = checked(
        root, {"setting": "LLM_TIMEOUT", "path": "agent.py", "line": 1}
    )

    assert problems == [
        read_beside_the_model(
            "LLM_TIMEOUT", 1, "agent.py", line_of('"gpt-4o"', written)
        )
    ]


# The second refusal does not spend the path budget twice


def test_a_setting_refused_once_is_saved_on_a_long_link_chain(tmp_path, root):
    (root / "agent.py").write_text(
        'import os\nMODEL = os.getenv("OPENAI_MODEL", "gpt-4o")\n', encoding="utf-8"
    )
    chain(root, "L", 12)
    destination = tmp_path / "out"
    submit = submitter(destination, root)
    not_the_default = payload(
        hard_constraints=["Be polite."],
        model={"setting": "OPENAI_MODEL", "name": "gpt-4.1", "path": "L0", "line": 2},
    )

    assert submit(not_the_default).get("is_error")
    second = submit(not_the_default)

    assert not second.get("is_error"), second
    assert saved(destination)["model"]["setting"] == "OPENAI_MODEL"
    assert saved(destination)["model"]["name"] == ""


# Credential words are whole words


@pytest.mark.parametrize(
    "setting",
    [
        "AUTHOR_MODEL",
        "CURIE_MODEL",
        "FIRST_PASS_MODEL",
        "TOKENIZER_MODEL",
        "KEYWORD_MODEL",
        "SECOND_PASS_LLM",
    ],
)
def test_a_model_setting_with_a_credential_word_inside_another_word_is_kept(
    root, setting
):
    (root / "llm.py").write_text(
        f'MODEL = os.getenv("{setting}", "gpt-4o")\n', encoding="utf-8"
    )

    problems, contract, _ = checked(
        root, {"setting": setting, "name": "gpt-4o", "path": "llm.py", "line": 1}
    )

    assert problems == []
    assert contract.model.setting == setting


@pytest.mark.parametrize(
    "setting",
    [
        "DB_PASS",
        "DB_PWD",
        "OPENAI_AUTH",
        "SENTRY_DSN",
        "OPENAI_API_KEY",
        "LLM_APIKEY",
        "MODEL_API_KEY",
        "DB_PASSWORD",
        "MODEL_CLIENTSECRET",
        "LLM_APITOKEN",
        "LLM_AUTHORIZATION",
        "MODEL_PASSCODE",
        "LLM_BASEURL",
        "OPENAI_KEY2_MODEL",
    ],
)
def test_a_credentials_setting_is_still_refused(root, setting):
    (root / "llm.py").write_text(
        f'MODEL = os.getenv("{setting}", "gpt-4o")\n', encoding="utf-8"
    )

    problems, _, _ = checked(
        root, {"setting": setting, "name": "gpt-4o", "path": "llm.py", "line": 1}
    )

    assert problems


# Refusals never repeat a credential's default


def test_the_credential_default_refusal_does_not_repeat_the_value(root):
    (root / "llm.py").write_text(
        'PASSWORD = os.getenv("DB_PASS", "hunter2")\n', encoding="utf-8"
    )

    problems, _, _ = checked(root, {"name": "hunter2", "path": "llm.py", "line": 1})

    assert problems
    assert all("hunter2" not in problem for problem in problems)


# More ways to write a setting's default


@pytest.mark.parametrize(
    "file, written",
    [
        pytest.param(
            "llm.kt",
            'val model = System.getenv("LLM_MODEL") ?: "gpt-4o"',
            id="kotlin-elvis",
        ),
        pytest.param(
            "llm.sh", 'MODEL="${LLM_MODEL:=gpt-4o}"', id="shell-assign-default"
        ),
        pytest.param("llm.sh", 'MODEL="${LLM_MODEL=gpt-4o}"', id="shell-assign-unset"),
    ],
)
def test_more_default_forms_are_read(root, file, written):
    (root / file).write_text(f"{written}\n", encoding="utf-8")

    problems, contract, _ = checked(
        root, {"setting": "LLM_MODEL", "name": "gpt-4o", "path": file, "line": 1}
    )

    assert problems == []
    assert (contract.model.setting, contract.model.name) == ("LLM_MODEL", "gpt-4o")


def test_a_setting_shaped_like_a_key_is_refused_without_being_repeated(root):
    shaped = "AKIA" + "QWERTYUIOPASDFGH"
    (root / "llm.py").write_text(
        f'MODEL = os.getenv("{shaped}", "gpt-4o")\n', encoding="utf-8"
    )

    problems, _, _ = checked(root, {"setting": shaped, "path": "llm.py", "line": 1})

    assert problems
    assert all(shaped not in problem for problem in problems)


# Other models written in the statement don't make the model's own setting a neighbour

VOICE = (
    "session = AgentSession(\n"
    '    stt=STT(model="nova-3"),\n'
    '    llm=LLM(model=os.getenv("LLM_MODEL", "gpt-4o")),\n'
    '    tts=TTS(model="sonic-2"),\n'
    ")\n"
)


@pytest.mark.parametrize(
    "written, model",
    [
        pytest.param(
            'agent = Agent(model=os.getenv("AGENT_MODEL", "gpt-4o"), '
            'embedder=Embedder(model="text-embedding-3-small"))\n',
            {"setting": "AGENT_MODEL", "name": "gpt-4o"},
            id="beside-an-embedder",
        ),
        pytest.param(
            VOICE, {"setting": "LLM_MODEL", "name": "gpt-4o"}, id="voice-wrapped"
        ),
        pytest.param(
            VOICE.replace(
                'os.getenv("LLM_MODEL", "gpt-4o")', 'os.environ["LLM_MODEL"]'
            ),
            {"setting": "LLM_MODEL"},
            id="voice-wrapped-no-default",
        ),
    ],
)
def test_a_setting_that_is_the_models_value_is_kept_beside_other_models(
    root, written, model
):
    (root / "agent.py").write_text(written, encoding="utf-8")

    problems, contract, _ = checked(root, {**model, "path": "agent.py", "line": 1})

    assert problems == []
    assert contract.model.setting == model["setting"]


def test_a_wrong_name_given_with_the_models_own_setting_keeps_the_setting(
    tmp_path, root
):
    (root / "agent.py").write_text(VOICE, encoding="utf-8")
    destination = tmp_path / "out"
    submit = submitter(destination, root)
    wrong = payload(
        hard_constraints=["Be polite."],
        model={"setting": "LLM_MODEL", "name": "nova-3", "path": "agent.py", "line": 1},
    )

    assert submit(wrong).get("is_error")
    second = submit(wrong)

    assert not second.get("is_error"), second
    assert saved(destination)["model"]["setting"] == "LLM_MODEL"
    assert saved(destination)["model"]["name"] == ""


# A setting read inside what a model is given, beside the model written there

TIMEOUT = 'os.getenv("LLM_TIMEOUT")'


@pytest.mark.parametrize(
    "file, written",
    [
        pytest.param(
            "agent.py",
            f'model = ChatOpenAI(model="gpt-4o", timeout={TIMEOUT})',
            id="model-target",
        ),
        pytest.param(
            "agent.py",
            f'self.model = ChatOpenAI(model="gpt-4o", timeout={TIMEOUT})',
            id="attribute-target",
        ),
        pytest.param(
            "agent.py",
            f'model: BaseChatModel = ChatOpenAI(model="gpt-4o", timeout={TIMEOUT})',
            id="annotated-target",
        ),
        pytest.param(
            "agent.py",
            f'agent = Agent(model=ChatOpenAI(model="gpt-4o", timeout={TIMEOUT}))',
            id="model-key-given-a-client",
        ),
        pytest.param(
            "agent.py",
            f'model = pick({TIMEOUT}, fallback=ChatOpenAI(model="gpt-4o"))',
            id="read-straight-under-the-model-target",
        ),
        pytest.param(
            "agent.ts",
            "init(this.model = pick(process.env.LLM_TIMEOUT, "
            'new ChatOpenAI({ model: "gpt-4o" })));',
            id="read-straight-under-a-model-attribute",
        ),
        pytest.param(
            "agent.py",
            f'llm = make_llm(model="gpt-4o", *extra({TIMEOUT}))',
            id="read-after-the-models-value-ends",
        ),
        pytest.param(
            "agent.ts",
            'const model = new ChatOpenAI({ model: "gpt-4o", timeout: process.env.LLM_TIMEOUT });',
            id="ts-model-target",
        ),
        pytest.param(
            "agent.ts",
            "const model: ChatOpenAI = new ChatOpenAI("
            '{ model: "gpt-4o", timeout: process.env.LLM_TIMEOUT });',
            id="ts-typed-target",
        ),
        pytest.param(
            "agent.ts",
            "const agent = new Agent({ model: new ChatOpenAI("
            '{ model: "gpt-4o", timeout: process.env.LLM_TIMEOUT }) });',
            id="ts-model-key-given-a-client",
        ),
        *(
            pytest.param(
                "agent.py",
                f'llm = ChatOpenAI({key}="gpt-4o", timeout={TIMEOUT})',
                id=key,
            )
            for key in (
                "model_name",
                "deployment_name",
                "model_id",
                "azure_deployment",
                "engine",
            )
        ),
        *(
            pytest.param(
                "agent.ts",
                f'const llm = new ChatOpenAI({{ {key}: "gpt-4o", timeout: process.env.LLM_TIMEOUT }});',
                id=f"ts-{key}",
            )
            for key in ("modelName", "modelId")
        ),
    ],
)
def test_a_setting_read_beside_a_written_model_is_refused_whatever_holds_it(
    root, file, written
):
    (root / file).write_text(f"{written}\n", encoding="utf-8")

    problems, _, _ = checked(root, {"setting": "LLM_TIMEOUT", "path": file, "line": 1})

    assert problems == [read_beside_the_model("LLM_TIMEOUT", 1, file, 1)]


MODEL_WRAPPED = WRAPPED.replace("llm = ", "model = ")


@pytest.mark.parametrize(
    "written, line",
    [
        pytest.param(MODEL_WRAPPED, 1, id="model-target-wrapped"),
        pytest.param(WRAPPED, 3, id="cited-on-the-settings-line"),
        pytest.param(MODEL_WRAPPED, 3, id="model-target-cited-on-the-settings-line"),
    ],
)
def test_a_setting_read_beside_a_model_in_a_wrapped_call_is_refused(
    root, written, line
):
    (root / "agent.py").write_text(written, encoding="utf-8")

    problems, _, _ = checked(
        root, {"setting": "LLM_TIMEOUT", "path": "agent.py", "line": line}
    )

    assert problems == [
        read_beside_the_model(
            "LLM_TIMEOUT", line, "agent.py", line_of('"gpt-4o"', written)
        )
    ]


def test_the_wrapped_model_with_its_name_is_dropped_on_the_second_submit(
    tmp_path, root
):
    (root / "agent.py").write_text(MODEL_WRAPPED, encoding="utf-8")
    destination = tmp_path / "out"
    submit = submitter(destination, root)
    beside = payload(
        hard_constraints=["Be polite."],
        model={
            "setting": "LLM_TIMEOUT",
            "name": "gpt-4o",
            "path": "agent.py",
            "line": 1,
        },
    )

    assert submit(beside).get("is_error")
    second = submit(beside)

    assert not second.get("is_error"), second
    assert saved(destination).get("model") is None


@pytest.mark.parametrize(
    "written, model, line",
    [
        pytest.param(
            VOICE,
            {"setting": "LLM_MODEL", "name": "gpt-4o"},
            3,
            id="voice-cited-on-its-llm-line",
        ),
        pytest.param(
            VOICE.replace("model=os.getenv", "model_name=os.getenv"),
            {"setting": "LLM_MODEL", "name": "gpt-4o"},
            1,
            id="voice-model-name-key",
        ),
        pytest.param(
            "session = AgentSession(\n"
            '    stt=STT(model="nova-3"),\n'
            "    llm=LLM(\n"
            '        model=os.getenv("LLM_MODEL", "gpt-4o"),\n'
            "    ),\n"
            ")\n",
            {"setting": "LLM_MODEL", "name": "gpt-4o"},
            4,
            id="voice-nested-wrap",
        ),
    ],
)
def test_the_models_own_setting_is_kept_beside_other_models_on_any_line(
    root, written, model, line
):
    (root / "agent.py").write_text(written, encoding="utf-8")

    problems, contract, _ = checked(root, {**model, "path": "agent.py", "line": line})

    assert problems == []
    assert (contract.model.setting, contract.model.name) == (
        model["setting"],
        model["name"],
    )


# Another component's model a few lines above the setting: in a function or class body, or in
# another call beside the one the setting is given to


@pytest.mark.parametrize(
    "file, written, line",
    [
        pytest.param(
            "agent.ts",
            "export async function entry(ctx) {\n"
            '  const stt = new deepgram.STT({ model: "nova-3" });\n'
            '  const llmModel = process.env.LLM_MODEL ?? "gpt-4o";\n'
            "  return llmModel;\n"
            "}\n",
            3,
            id="ts-function-body",
        ),
        pytest.param(
            "agent.ts",
            "export async function entry(ctx) {\n"
            '  const model = "nova-3";\n'
            '  const llmModel = process.env.LLM_MODEL ?? "gpt-4o";\n'
            "  return llmModel;\n"
            "}\n",
            3,
            id="ts-function-body-with-a-model-constant",
        ),
        pytest.param(
            "Agent.kt",
            "class Agent {\n"
            '    val model = "nova-3"\n'
            '    val llm = System.getenv("LLM_MODEL") ?: "gpt-4o"\n'
            "}\n",
            3,
            id="kotlin-class-body-with-a-model-field",
        ),
        pytest.param(
            "Agent.scala",
            "object Agent {\n"
            "  def run(): Unit = {\n"
            '    val model = "nova-3"\n'
            '    val llm = sys.env.getOrElse("LLM_MODEL", "gpt-4o")\n'
            "  }\n"
            "}\n",
            4,
            id="scala-method-body-after-equals-with-a-model-constant",
        ),
        pytest.param(
            "agent.ts",
            "switch (mode) {\n"
            '  case "voice": {\n'
            '    const model = "nova-3";\n'
            '    const llmModel = process.env.LLM_MODEL ?? "gpt-4o";\n'
            "  }\n"
            "}\n",
            4,
            id="ts-case-block-with-a-model-constant",
        ),
        pytest.param(
            "Agent.kt",
            "val handler = { ctx: Ctx ->\n"
            '    val model = "nova-3"\n'
            '    val llm = System.getenv("LLM_MODEL") ?: "gpt-4o"\n'
            "}\n",
            3,
            id="kotlin-assigned-lambda-with-a-model-constant",
        ),
        pytest.param(
            "Agent.kt",
            "val handler = {\n"
            '    model = "nova-3"\n'
            '    val llm = System.getenv("LLM_MODEL") ?: "gpt-4o"\n'
            "}\n",
            3,
            id="kotlin-assigned-lambda-setting-a-model-at-the-line-start",
        ),
        pytest.param(
            "agent.groovy",
            "def run = {\n"
            '    def model = "nova-3"\n'
            '    def llm = System.getenv("LLM_MODEL") ?: "gpt-4o"\n'
            "}\n",
            3,
            id="groovy-assigned-closure-with-a-model-constant",
        ),
        pytest.param(
            "agent.swift",
            "let configure = { (ctx: Context) in\n"
            '    let model = "nova-3"\n'
            '    let llm = ProcessInfo.processInfo.environment["LLM_MODEL"] ?? "gpt-4o"\n'
            "}\n",
            3,
            id="swift-assigned-closure-with-a-model-constant",
        ),
        pytest.param(
            "agent.swift",
            "func make() -> () -> String {\n"
            "    return {\n"
            '        let model = "nova-3"\n'
            '        let llm = ProcessInfo.processInfo.environment["LLM_MODEL"] ?? "gpt-4o"\n'
            "        return llm\n"
            "    }\n"
            "}\n",
            4,
            id="swift-returned-closure-with-a-model-constant",
        ),
        pytest.param(
            "Agent.kt",
            "fun handler(): () -> String {\n"
            "    return {\n"
            '        val model = "nova-3"\n'
            '        val llm = System.getenv("LLM_MODEL") ?: "gpt-4o"\n'
            "        llm\n"
            "    }\n"
            "}\n",
            4,
            id="kotlin-returned-lambda-with-a-model-constant",
        ),
        pytest.param(
            "agent.ts",
            "function f() {\n"
            "  {\n"
            '    const model = "nova-3";\n'
            '    const llm = process.env.LLM_MODEL ?? "gpt-4o";\n'
            "  }\n"
            "}\n",
            4,
            id="ts-block-straight-inside-a-block-with-a-model-constant",
        ),
        pytest.param(
            "agent.py",
            "agent = Agent(\n"
            '    model="gpt-4o-mini",\n'
            "    llm=LLM(\n"
            '        model=os.getenv("LLM_MODEL", "gpt-4o"),\n'
            "    ),\n"
            ")\n",
            4,
            id="the-models-own-key-in-a-call-inside-a-call-with-a-model",
        ),
        pytest.param(
            "agent.ts",
            "const session = new AgentSession({\n"
            '  model: "gpt-4o-mini",\n'
            "  llm: new LLM({\n"
            '    model: process.env.LLM_MODEL ?? "gpt-4o",\n'
            "  }),\n"
            "});\n",
            4,
            id="the-models-own-key-in-a-literal-inside-a-literal-with-a-model",
        ),
        pytest.param(
            "agent.py",
            'llm = os.getenv("LLM_MODEL", "gpt-4o"); stt = STT(model="nova-3")\n',
            1,
            id="another-statement-after-a-semicolon-writes-a-model",
        ),
        pytest.param(
            "agent.py",
            'model = os.getenv("LLM_MODEL", "gpt-4o"); stt = STT(model="nova-3")\n',
            1,
            id="model-target-with-another-statement-after-a-semicolon",
        ),
        pytest.param(
            "agent.ts",
            'const stt = new STT({ model: "nova-3" }); '
            'const llm = process.env.LLM_MODEL ?? "gpt-4o";\n',
            1,
            id="another-statement-before-a-semicolon-writes-a-model",
        ),
        pytest.param(
            "Agent.java",
            "public class Agent {\n"
            '    private final Stt stt = new Stt(model = "nova-3");\n'
            '    private final String llm = System.getenv().getOrDefault("LLM_MODEL", "gpt-4o");\n'
            "}\n",
            3,
            id="java-class-body",
        ),
        pytest.param(
            "Agent.kt",
            "class Agent {\n"
            '    val stt = STT(model = "nova-3")\n'
            '    val llm = System.getenv("LLM_MODEL") ?: "gpt-4o"\n'
            "}\n",
            3,
            id="kotlin-class-body",
        ),
        pytest.param(
            "agent.ts",
            "export const config = {\n"
            '  stt: { model: "nova-3" },\n'
            '  llm: process.env.LLM_MODEL ?? "gpt-4o",\n'
            "};\n",
            3,
            id="ts-object-beside-another",
        ),
        pytest.param(
            "agent.py",
            "agent = Agent(\n"
            '    stt=STT(model="nova-3"),\n'
            '    llm=LLM(os.getenv("LLM_MODEL", "gpt-4o")),\n'
            ")\n",
            3,
            id="read-in-a-call-beside-another",
        ),
        pytest.param(
            "agent.py",
            "agent = create_agent(\n"
            '    init_chat_model(os.getenv("LLM_MODEL", "gpt-4o")),\n'
            '    embeddings=OpenAIEmbeddings(model="text-embedding-3-small"),\n'
            ")\n",
            2,
            id="read-before-a-call-beside-it",
        ),
        # A read in a function, method or lambda body given inside a literal or call that
        # writes another component's model: the body is the agent's code, not that literal.
        pytest.param(
            "worker.ts",
            "export default {\n"
            '  model: "nova-3",\n'
            "  async fetch(request, env) {\n"
            '    const llm = process.env.LLM_MODEL ?? "gpt-4o";\n'
            "  },\n"
            "};\n",
            4,
            id="ts-method-body-in-an-exported-literal",
        ),
        pytest.param(
            "worker.ts",
            "export default {\n"
            '  model: "nova-3",\n'
            "  async fetch(request, env) {\n"
            '    const llm = process.env.LLM_MODEL ?? "gpt-4o";\n'
            + "    log(llm);\n"
            * 30
            + "  },\n"
            "};\n",
            4,
            id="ts-long-method-body-in-an-exported-literal",
        ),
        pytest.param(
            "agent.ts",
            "function make() {\n"
            "  return {\n"
            '    model: "nova-3",\n'
            "    run: async () => {\n"
            '      const llm = process.env.LLM_MODEL ?? "gpt-4o";\n'
            "    },\n"
            "  };\n"
            "}\n",
            5,
            id="ts-arrow-body-in-a-returned-literal",
        ),
        pytest.param(
            "agent.ts",
            "const agent = createVoiceAgent({\n"
            '  model: "nova-3",\n'
            "  onStart: async () => {\n"
            '    const llm = process.env.LLM_MODEL ?? "gpt-4o";\n'
            "  },\n"
            "});\n",
            4,
            id="ts-arrow-body-in-a-literal-given-to-a-call",
        ),
        pytest.param(
            "Bot.kt",
            "val bot = Bot(\n"
            '    model = "nova-3",\n'
            "    handler = { ctx ->\n"
            '        val llm = System.getenv("LLM_MODEL") ?: "gpt-4o"\n'
            "    },\n"
            ")\n",
            4,
            id="kotlin-lambda-given-to-a-call",
        ),
        pytest.param(
            "Agent.swift",
            "let agent = VoiceAgent(\n"
            '    model: "whisper-1",\n'
            "    onStart: {\n"
            '        let llm = ProcessInfo.processInfo.environment["LLM_MODEL"] ?? "gpt-4o"\n'
            "    }\n"
            ")\n",
            4,
            id="swift-closure-given-to-a-call",
        ),
        pytest.param(
            "agent.groovy",
            'agent(model: "nova-3", handler: {\n'
            '    def llm = System.getenv("LLM_MODEL") ?: "gpt-4o"\n'
            "})\n",
            2,
            id="groovy-closure-given-to-a-call",
        ),
        pytest.param(
            "agent.py",
            "pipeline = Pipeline(\n"
            '    model="whisper-1",\n'
            "    on_start=lambda: LLM(\n"
            '        os.getenv("LLM_MODEL", "gpt-4o"),\n'
            "    ),\n"
            ")\n",
            4,
            id="python-lambda-given-to-a-call",
        ),
        # A { after a word that opens code, not a struct literal: its first line is not a key.
        pytest.param(
            "agent.go",
            "if voice {\n"
            '\tstt := NewSTT(model: "nova-3")\n'
            '\tllm := getenvOr("LLM_MODEL", "gpt-4o")\n'
            "}\n",
            3,
            id="go-block-opening-on-a-short-declaration",
        ),
        pytest.param(
            "Agent.kt",
            "fun handler() = run {\n"
            '    model = "nova-3"\n'
            '    val llm = System.getenv("LLM_MODEL") ?: "gpt-4o"\n'
            "}\n",
            3,
            id="kotlin-run-block-assigning-a-model",
        ),
    ],
)
@pytest.mark.parametrize(
    "given", [{}, {"name": "gpt-4o"}], ids=["setting", "name-and-setting"]
)
def test_the_models_own_setting_is_kept_beside_another_components_model(
    root, file, written, line, given
):
    (root / file).write_text(written, encoding="utf-8")
    model = {"setting": "LLM_MODEL", **given}

    problems, contract, _ = checked(root, {**model, "path": file, "line": line})

    assert problems == []
    assert (contract.model.setting, contract.model.name) == (
        "LLM_MODEL",
        given.get("name", ""),
    )


def test_a_rust_block_with_a_model_constant_keeps_the_setting(root):
    # The setting alone: a default after unwrap_or is not read as one, so a name given with it
    # is refused for that reason, as before this rule.
    (root / "main.rs").write_text(
        "let llm = {\n"
        '    let model = "nova-3";\n'
        '    std::env::var("LLM_MODEL").unwrap_or("gpt-4o".to_string())\n'
        "};\n",
        encoding="utf-8",
    )

    problems, contract, _ = checked(
        root, {"setting": "LLM_MODEL", "path": "main.rs", "line": 3}
    )

    assert problems == []
    assert contract.model.setting == "LLM_MODEL"


@pytest.mark.parametrize(
    ("file", "written"),
    [
        pytest.param(
            "agent.py",
            "llm = ChatOpenAI(\n"
            '    stt=STT(model="nova-3"),\n'
            '    model="gpt-4o",\n'
            '    timeout=os.getenv("LLM_TIMEOUT"),\n'
            ")\n",
            id="the-calls-own-model-beside-another",
        ),
        pytest.param(
            "agent.py",
            "def build():\n"
            "    return ChatOpenAI(\n"
            '        model="gpt-4o",\n'
            '        timeout=os.getenv("LLM_TIMEOUT"),\n'
            "    )\n",
            id="wrapped-call-in-a-body",
        ),
        pytest.param(
            "agent.py",
            "config = {\n"
            '    "model": "gpt-4o",\n'
            '    "timeout": os.getenv("LLM_TIMEOUT"),\n'
            "}\n",
            id="quoted-key-of-a-literal-after-equals",
        ),
        pytest.param(
            "agent.ts",
            "const config = {\n"
            '  model: "gpt-4o",\n'
            "  timeout: process.env.LLM_TIMEOUT,\n"
            "};\n",
            id="bare-key-of-a-literal-after-equals",
        ),
        pytest.param(
            "agent.ts",
            "const llm = new ChatOpenAI({\n"
            '  temperature: 0, model: "gpt-4o",\n'
            "  timeout: process.env.LLM_TIMEOUT,\n"
            "});\n",
            id="key-after-a-comma-in-a-literal-given-to-a-call",
        ),
        pytest.param(
            "agent.py",
            "config = {\n"
            "    # which model\n"
            '    "model": "gpt-4o",\n'
            '    "timeout": os.getenv("LLM_TIMEOUT"),\n'
            "}\n",
            id="key-after-a-comment-line",
        ),
        pytest.param(
            "agent.py",
            "config = {  # the client\n"
            '    "model": "gpt-4o",\n'
            '    "timeout": os.getenv("LLM_TIMEOUT"),\n'
            "}\n",
            id="key-after-a-comment-on-the-brace-line",
        ),
        pytest.param(
            "agent.ts",
            "const config = {\n"
            "  temperature: 0, // warm\n"
            '  model: "gpt-4o",\n'
            "  timeout: process.env.LLM_TIMEOUT,\n"
            "};\n",
            id="key-after-a-comment-ending-the-line-before",
        ),
        pytest.param(
            "agent.ts",
            "const config = {\n"
            '  /* which */ model: "gpt-4o",\n'
            "  timeout: process.env.LLM_TIMEOUT,\n"
            "};\n",
            id="key-after-a-block-comment",
        ),
        pytest.param(
            "agent.py",
            "def config():\n"
            "    return {\n"
            '        "model": "gpt-4o",\n'
            '        "timeout": os.getenv("LLM_TIMEOUT"),\n'
            "    }\n",
            id="returned-literal",
        ),
        pytest.param(
            "agent.ts",
            "export default {\n"
            '  model: "gpt-4o",\n'
            "  timeout: process.env.LLM_TIMEOUT,\n"
            "};\n",
            id="default-exported-literal",
        ),
        pytest.param(
            "agent.ts",
            "function cfg() {\n"
            "  return {\n"
            '    model: "gpt-4o",\n'
            "    timeout: process.env.LLM_TIMEOUT,\n"
            "  };\n"
            "}\n",
            id="ts-returned-literal",
        ),
        pytest.param(
            "agent.tsx",
            "<Chat config={{\n"
            '  model: "gpt-4o",\n'
            "  timeout: process.env.LLM_TIMEOUT,\n"
            "}} />\n",
            id="literal-straight-inside-a-brace",
        ),
        pytest.param(
            "agent.py",
            "llm = ChatOpenAI(\n"
            '    model="gpt-4o",\n'
            "    model_kwargs={\n"
            '        "timeout": float(os.getenv("LLM_TIMEOUT", "0")),\n'
            "    },\n"
            ")\n",
            id="read-in-a-literal-inside-the-call",
        ),
        pytest.param(
            "agent.py",
            "llm = ChatOpenAI(\n"
            '    model="gpt-4o",\n'
            "    http_client=Client(\n"
            '        timeout=os.getenv("LLM_TIMEOUT"),\n'
            "    ),\n"
            ")\n",
            id="read-in-a-call-inside-the-call",
        ),
        pytest.param(
            "agent.py",
            "llm = ChatOpenAI(\n"
            '    model="gpt-4o",\n'
            "    http_client=Client(\n"
            '        timeout=os.getenv("LLM_TIMEOUT"),\n'
            "    ),\n" + "".join(f"    arg{i}={i},\n" for i in range(25)) + ")\n",
            id="read-in-a-call-inside-a-call-still-open-long-after",
        ),
        pytest.param(
            "agent.ts",
            "const llm = new ChatOpenAI({\n"
            '  model: "gpt-4o",\n'
            "  configuration: {\n"
            "    timeout: process.env.LLM_TIMEOUT,\n"
            "  },\n"
            "});\n",
            id="read-in-a-literal-inside-the-literal",
        ),
        pytest.param(
            "agent.py",
            "llm = ChatOpenAI(\n"
            '    model="gpt-4o",\n'
            "    timeouts=[\n"
            '        os.getenv("LLM_TIMEOUT"),\n'
            "    ],\n"
            ")\n",
            id="read-in-a-list-inside-the-call",
        ),
        pytest.param(
            "agent.ts",
            'const llm = new ChatOpenAI({ model: "gpt-4o", timeout: process.env.LLM_TIMEOUT });\n',
            id="one-statement-ending-in-a-semicolon",
        ),
        pytest.param(
            "agent.py",
            'llm = ChatOpenAI(model="gpt-4o", stop=";", timeout=os.getenv("LLM_TIMEOUT")); x = 1\n',
            id="semicolons-in-a-string-and-after-the-call",
        ),
        pytest.param(
            "agent.py",
            'llm = ChatOpenAI(model="gpt-4o", stop=");", timeout=os.getenv("LLM_TIMEOUT"))\n',
            id="a-closing-bracket-and-semicolon-in-a-string",
        ),
        pytest.param(
            "agent.ts",
            'const llm = new ChatOpenAI({ model: "gpt-4o", /* }); */ '
            "timeout: process.env.LLM_TIMEOUT });\n",
            id="closing-brackets-and-a-semicolon-in-a-comment",
        ),
        pytest.param(
            "agent.ts",
            'const llm = new ChatOpenAI({ model: "gpt-4o", callbacks: [() => { log(); }], '
            "timeout: process.env.LLM_TIMEOUT });\n",
            id="a-semicolon-inside-a-function-given-to-the-call",
        ),
        pytest.param(
            "agent.py",
            "llm = ChatOpenAI(\n"
            '    model="gpt-4o",\n'
            '    timeout=lambda: os.getenv("LLM_TIMEOUT"),\n'
            ")\n",
            id="read-as-a-lambdas-value-in-the-call",
        ),
        pytest.param(
            "agent.ts",
            "const llm = new ChatOpenAI({\n"
            '  model: "gpt-4o",\n'
            "  configuration: { timeout: process.env.LLM_TIMEOUT },\n"
            "});\n",
            id="read-in-a-literal-given-in-the-call-on-one-line",
        ),
        pytest.param(
            "main.rs",
            "let cfg = Config {\n"
            '    model: "gpt-4o".into(),\n'
            '    timeout: env::var("LLM_TIMEOUT").ok(),\n'
            "};\n",
            id="rust-struct-literal",
        ),
        pytest.param(
            "main.rs",
            "let cfg = Config {\n"
            "    // the chat model\n"
            '    model: "gpt-4o".into(),\n'
            '    timeout: env::var("LLM_TIMEOUT").ok(),\n'
            "};\n",
            id="rust-struct-literal-with-a-comment-before-its-first-key",
        ),
        pytest.param(
            "main.go",
            "cfg := Config{\n"
            '\tmodel: "gpt-4o",\n'
            '\ttimeout: os.Getenv("LLM_TIMEOUT"),\n'
            "}\n",
            id="go-composite-literal",
        ),
    ],
)
def test_a_setting_beside_the_model_its_own_call_is_given_is_still_refused(
    root, file, written
):
    (root / file).write_text(written, encoding="utf-8")
    line = written.count("\n", 0, written.index("LLM_TIMEOUT")) + 1

    problems, _, _ = checked(
        root, {"setting": "LLM_TIMEOUT", "path": file, "line": line}
    )

    assert problems == [
        read_beside_the_model("LLM_TIMEOUT", line, file, line_of('"gpt-4o"', written))
    ]


# A long line of model keys is read in one pass

KEYS_LINE = 256 * 1024


@pytest.mark.parametrize(
    "key", ["model=", '"model": ', "model=\"x' "], ids=["kwarg", "dict", "odd-quotes"]
)
def test_a_long_line_of_model_keys_is_checked_quickly(root, key):
    head = 'x = f(os.getenv("LLM_MODEL", "gpt-4o"), '
    (root / "agent.py").write_text(
        head + key * ((KEYS_LINE - len(head)) // len(key)) + ")\n", encoding="utf-8"
    )

    _, _, took = checked(
        root, {"setting": "LLM_MODEL", "name": "gpt-4o", "path": "agent.py", "line": 1}
    )

    assert took < QUICK_SECONDS


def test_a_long_line_of_model_keys_before_the_cited_line_is_checked_quickly(root):
    head = "x = f(\n"
    keys = "model=" * (KEYS_LINE // len("model="))
    (root / "agent.py").write_text(
        head + keys + '\n    os.getenv("LLM_MODEL", "gpt-4o"),\n)\n', encoding="utf-8"
    )

    _, _, took = checked(
        root, {"setting": "LLM_MODEL", "name": "gpt-4o", "path": "agent.py", "line": 3}
    )

    assert took < QUICK_SECONDS


@pytest.mark.parametrize("opener", ["(", "[", "{"], ids=["paren", "square", "brace"])
@pytest.mark.parametrize(
    "before", [False, True], ids=["on-the-cited-line", "before-the-cited-line"]
)
def test_many_reads_inside_deep_brackets_are_checked_quickly(root, opener, before):
    # Half open brackets, half reads of the setting inside them: each read finds its owner
    # without walking the brackets still open.
    reads = '"LLM_MODEL",' * (KEYS_LINE // 2 // len('"LLM_MODEL",'))
    if before:
        # Braces that hold values ("{,"), each opened before the cited line and still open at it.
        unit = opener + "," if opener == "{" else opener
        brackets = "".join(
            unit * (KEYS_LINE // 2 // 20 // len(unit)) + "\n" for _ in range(20)
        )
        text, line = brackets + reads + "\n", 21
    else:
        text, line = "x = " + opener * (KEYS_LINE // 2) + reads + "\n", 1
    (root / "agent.py").write_text(text, encoding="utf-8")

    _, _, took = checked(
        root, {"setting": "LLM_MODEL", "path": "agent.py", "line": line}
    )

    assert took < QUICK_SECONDS


@pytest.mark.parametrize(
    "file, text, line",
    [
        pytest.param(
            "llm.py",
            'm = os.getenv("OPENAI_MODEL", "gpt-4o")\n',
            1,
            id="a-line-without-it",
        ),
        pytest.param(
            "llm.py",
            'p.a(\n    metavar="MODEL",\n    default="gpt-4o",\n)\n',
            3,
            id="on-the-line-above",
        ),
        pytest.param("llm.kt", SHOWN_WORD + "\n", 1, id="not-python"),
    ],
)
def test_nothing_more_is_read_for_a_name_alone(monkeypatch, root, file, text, line):
    def called(*_):
        raise AssertionError("the names of the statement were read")

    monkeypatch.setattr(model_citation, "_named_elsewhere", called)
    (root / file).write_text(text, encoding="utf-8")

    checked(root, {"name": "gpt-4o", "path": file, "line": line})


# A credential's name shaped like a key is never repeated


def test_the_default_of_a_key_shaped_credential_is_refused_without_naming_it(root):
    owner = "AKIA" + "QWERTYUIOPASDFGH" + "_KEY"
    (root / "llm.py").write_text(
        f'KEY = os.getenv("{owner}", "gpt-4o")\n', encoding="utf-8"
    )

    problems, _, _ = checked(root, {"name": "gpt-4o", "path": "llm.py", "line": 1})

    assert problems == [a_credentials_default("a setting", 1, "llm.py")]
    assert all(owner not in problem for problem in problems)


def test_the_definition_the_reading_is_shown_leaves_out_the_prompt_check(
    tmp_path, monkeypatch
):
    # The record is this kit's own bookkeeping, not part of the assistant, as in the digest.
    from fi.alk.harness.provider_import import PROMPT_CHECK
    from fi.alk.harness.sources import ProviderSource
    from fi.alk.harness.understand import (
        PROVIDER_IMPORT_PROFILE_PATH_ENV,
        _provider_import_briefing,
    )

    profile = {
        "provider": "vapi",
        "model": {"messages": [{"role": "system", "content": "Take bookings."}]},
        PROMPT_CHECK: "unchanged",
    }
    shown = ProviderSource(name="pair", profile=profile).briefing()
    assert "Take bookings." in shown and PROMPT_CHECK not in shown

    named = tmp_path / "provider-import-profile.json"
    named.write_text(json.dumps(profile), encoding="utf-8")
    monkeypatch.setenv(PROVIDER_IMPORT_PROFILE_PATH_ENV, str(named))
    briefed = _provider_import_briefing()
    assert "Take bookings." in briefed and PROMPT_CHECK not in briefed


@pytest.mark.parametrize("url_path", ["", "/mcp", "/api/v1/mcp/"])
def test_runtime_tool_service_accepts_valid_url_path(url_path):
    from fi.alk.harness.contract import RuntimeToolService

    svc = RuntimeToolService(
        command=["python", "-m", "mcp_server.server"],
        port=8001,
        url_environment="MCP_SERVER_URL",
        url_path=url_path,
    )
    assert svc.url_path == url_path
    dumped = svc.model_dump(mode="json")
    if url_path == "":
        assert "url_path" not in dumped
    else:
        assert dumped["url_path"] == url_path


def test_runtime_tool_service_url_path_schema_exposes_pattern_and_max_length():
    from fi.alk.harness.contract import RuntimeToolService

    schema = RuntimeToolService.model_json_schema()["properties"]["url_path"]
    assert schema["maxLength"] == 256
    assert schema["pattern"] == r"^((/[A-Za-z0-9._~-]+)+/?)?$"


@pytest.mark.parametrize(
    ("bad_path", "expected_match"),
    [
        ("mcp", None),
        ("/", None),
        ("//mcp", None),
        ("/a/../b", "runtime_tool_service_url_path_invalid"),
        ("/./mcp", "runtime_tool_service_url_path_invalid"),
        ("/mcp?x=1", None),
        ("/mcp#f", None),
        ("/m cp", None),
        ("/%2e%2e", None),
        ("/{{WORLD_DATABASE_URL}}", None),
        ("/w/tok", "runtime_tool_service_url_path_invalid"),
        ("/w", "runtime_tool_service_url_path_invalid"),
        ("/" + "a" * 256, None),
    ],
)
def test_runtime_tool_service_rejects_invalid_url_path(bad_path, expected_match):
    from pydantic import ValidationError

    from fi.alk.harness.contract import RuntimeToolService

    with pytest.raises(ValidationError, match=expected_match):
        RuntimeToolService(
            command=["python", "-m", "mcp_server.server"],
            port=8001,
            url_environment="MCP_SERVER_URL",
            url_path=bad_path,
        )
