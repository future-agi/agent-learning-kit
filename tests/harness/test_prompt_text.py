"""A prompt named by its lines is saved as its text when the lines hold one string made only of
plain literals, and as written otherwise. Nothing in the customer's file is run."""

from __future__ import annotations

import ast
import asyncio
import json
import shutil
from collections.abc import Mapping
from pathlib import Path

import pytest

from fi.alk.harness import prompt_text as prompt_text_mod
from fi.alk.harness.contract import (
    AgentContract,
    DeclaredWorker,
    PromptSource,
    RuleSource,
)
from fi.alk.harness.prompt_text import StaticBinding
from fi.alk.harness.tools import _copy_prompt, contract_tools
from fi.alk.providers.agent import build_authored_agent

REPO = Path(__file__).resolve().parents[2]
PYDANTIC_AI = REPO / "examples" / "harness" / "pydantic_ai_support" / "agent.py"
SENTENCE = (
    "You are a customer support agent for an online store. Use the tools to look up orders and "
    "start returns, and never guess an order's status. Answer briefly."
)


def copied(root: Path, source: str, start: int, end: int, name: str = "agent.py"):
    """What the copy saves for lines ``start``-``end``, and the text it offers (empty when the
    lines stay as written)."""
    (root / name).write_text(source, encoding="utf-8", newline="")
    contract = AgentContract(
        agent="a",
        system_prompt_excerpt="quoted",
        system_prompt_from=[PromptSource(path=name, start_line=start, end_line=end)],
    )
    as_text: list[str] = []
    assert _copy_prompt(contract, root, as_text=as_text) == []
    return contract.system_prompt_excerpt, as_text


def as_written(source: str, start: int, end: int) -> str:
    return "\n".join(source.split("\n")[start - 1 : end])


# The reference agent's prompt


def _reference(tmp_path: Path) -> tuple[Path, int, int]:
    """The Pydantic AI reference agent, and the lines its ``instructions=(`` call spans."""
    shutil.copy(PYDANTIC_AI, tmp_path / "agent.py")
    lines = PYDANTIC_AI.read_text(encoding="utf-8").split("\n")
    opens = next(
        index for index, line in enumerate(lines, 1) if "instructions=(" in line
    )
    return tmp_path, opens, opens + 3


def test_the_reference_agents_prompt_is_saved_as_its_sentence(tmp_path) -> None:
    root, opens, closes = _reference(tmp_path)
    source = (root / "agent.py").read_text(encoding="utf-8")

    excerpt, as_text = copied(root, source, opens, closes)

    assert excerpt == as_written(source, opens, closes)
    assert as_text == [SENTENCE]


def test_named_tightly_the_reference_agents_prompt_is_its_sentence(tmp_path) -> None:
    root, opens, closes = _reference(tmp_path)
    source = (root / "agent.py").read_text(encoding="utf-8")

    assert copied(root, source, opens + 1, closes - 1)[1] == [SENTENCE]


def test_named_loosely_the_whole_call_stays_as_written(tmp_path) -> None:
    # The agent's other arguments are on these lines too; text would drop them.
    root, opens, closes = _reference(tmp_path)
    source = (root / "agent.py").read_text(encoding="utf-8")

    excerpt, as_text = copied(root, source, opens - 1, closes + 2)

    assert as_text == []
    assert excerpt == as_written(source, opens - 1, closes + 2)


def test_through_the_save_the_reference_agents_prompt_is_its_sentence(tmp_path) -> None:
    root, opens, closes = _reference(tmp_path)
    destination = tmp_path / "out"
    server = contract_tools(destination, source_root=root)
    submit = next(tool for tool in server.tools if tool.name == "submit_contract")

    result = asyncio.run(
        submit.handler(
            {
                "agent": "support",
                "modality": "chat",
                "real_use_cases": ["a return"],
                "tools": [{"name": "look_up_order", "args": ["order_id"]}],
                # The quote is checked against the lines as written, then the text is kept.
                "system_prompt_excerpt": "You are a customer support agent ... Answer briefly.",
                "system_prompt_from": [
                    {"path": "agent.py", "start_line": opens, "end_line": closes}
                ],
            }
        )
    )

    assert not result.get("is_error"), result
    saved = json.loads((destination / "contract.json").read_text(encoding="utf-8"))
    assert saved["system_prompt_excerpt"] == SENTENCE


# Each row of the rule


@pytest.mark.parametrize(
    ("source", "start", "end", "text"),
    [
        pytest.param('PROMPT = "Be brief."\n', 1, 1, "Be brief.", id="one-literal"),
        pytest.param(
            'PROMPT: str = "Be brief."\n', 1, 1, "Be brief.", id="annotated-name"
        ),
        pytest.param(
            'PROMPT = "Line one.\\nLine two."\n',
            1,
            1,
            "Line one.\nLine two.",
            id="escapes-resolved",
        ),
        pytest.param(
            'PROMPT = (\n    "Be "\n    "brief."\n)\n',
            1,
            4,
            "Be brief.",
            id="side-by-side",
        ),
        pytest.param(
            'PROMPT = "Be " + "brief."\n', 1, 1, "Be brief.", id="joined-with-plus"
        ),
        pytest.param(
            'PROMPT = f"Be {{brief}}."\n', 1, 1, "Be {brief}.", id="f-string-no-gaps"
        ),
        pytest.param(
            'agent = Agent(\n    instructions="Be brief.",  # the persona\n)\n',
            2,
            2,
            "Be brief.",
            id="an-argument",
        ),
        pytest.param(
            'PROMPT = """\nBe brief.\nBe kind.\n"""\n',
            1,
            4,
            "\nBe brief.\nBe kind.\n",
            id="triple-quoted-whole",
        ),
        pytest.param(
            'PROMPT = """\nBe brief.\nBe kind.\n"""\n',
            2,
            3,
            "Be brief.\nBe kind.",
            id="inside-a-triple-quoted-string",
        ),
    ],
)
def test_one_plain_string_is_saved_as_its_text(
    tmp_path, source, start, end, text
) -> None:
    assert copied(tmp_path, source, start, end)[1] == [text]


@pytest.mark.parametrize(
    ("source", "start", "end"),
    [
        pytest.param('PROMPT = f"Hi {name}."\n', 1, 1, id="f-string-with-a-gap"),
        pytest.param('PROMPT = "Hi {}.".format(name)\n', 1, 1, id="format"),
        pytest.param('PROMPT = "Hi %s." % name\n', 1, 1, id="percent"),
        pytest.param('PROMPT = "Hi " + name\n', 1, 1, id="plus-a-name"),
        pytest.param('PROMPT = "Hi " + who()\n', 1, 1, id="plus-a-call"),
        pytest.param('PROMPT = dedent("Be brief.")\n', 1, 1, id="a-call-around-it"),
        pytest.param('PROMPT = "Be brief.".strip()\n', 1, 1, id="a-method-on-it"),
        pytest.param("PROMPT = BASE\n", 1, 1, id="a-name-defined-elsewhere"),
        pytest.param('A = "Be brief."\nB = "Be kind."\n', 1, 2, id="two-strings"),
        pytest.param('PROMPT = b"Be brief."\n', 1, 1, id="bytes"),
        pytest.param("PROMPT = 42\n", 1, 1, id="not-a-string"),
        pytest.param(
            'PROMPT = """\nBe brief.\n"""\n', 2, 3, id="a-quote-mark-on-the-lines"
        ),
        pytest.param(
            'agent = Agent(instructions="Be brief.")\n', 1, 1, id="the-call-on-the-line"
        ),
        pytest.param(
            'PROMPT = "Be brief."\nprint(PROMPT)\n', 1, 2, id="more-code-on-the-lines"
        ),
        pytest.param('import os\nDB = "x"\n', 1, 2, id="a-statement-before-it"),
        pytest.param(
            'PROMPT = "Be brief."\ndef broken(:\n', 1, 1, id="a-file-that-doesnt-parse"
        ),
        pytest.param(
            'X = 1\rPROMPT = "Be brief."\n', 1, 1, id="a-lone-carriage-return"
        ),
        # Python counts the lone carriage return as a line end and the copy does not: read from
        # the parse, line 2 would be the other string.
        pytest.param(
            '# note\rPROMPT = "Wrong."\nPROMPT = "Right."\n',
            2,
            2,
            id="a-lone-carriage-return-shifts-the-lines",
        ),
    ],
)
def test_anything_else_stays_as_written(tmp_path, source, start, end) -> None:
    excerpt, as_text = copied(tmp_path, source, start, end)

    assert as_text == []
    assert excerpt == as_written(source, start, end)


def test_a_prompt_file_that_is_not_python_is_text_already(tmp_path) -> None:
    source = 'You are "Ava".\nAnswer briefly.\n'

    as_text = copied(tmp_path, source, 1, 2, name="prompt.md")[1]

    assert as_text == ['You are "Ava".\nAnswer briefly.']


def test_all_parts_or_none(tmp_path) -> None:
    (tmp_path / "persona.py").write_text('PERSONA = "Be brief."\n', encoding="utf-8")
    (tmp_path / "rules.py").write_text('RULES = f"Serve {shop}."\n', encoding="utf-8")
    (tmp_path / "extra.md").write_text("Be kind.\n", encoding="utf-8")

    def parts(*names: str) -> tuple[str, list[str]]:
        contract = AgentContract(
            agent="a",
            system_prompt_excerpt="quoted",
            system_prompt_from=[
                PromptSource(path=name, start_line=1, end_line=1) for name in names
            ],
        )
        as_text: list[str] = []
        assert _copy_prompt(contract, tmp_path, as_text=as_text) == []
        return contract.system_prompt_excerpt, as_text

    assert parts("persona.py", "extra.md")[1] == ["Be brief.\n\nBe kind."]
    # One part only known when the agent runs: every part stays as written.
    assert parts("persona.py", "rules.py") == (
        'PERSONA = "Be brief."\n\nRULES = f"Serve {shop}."',
        [],
    )


def test_the_customers_code_is_never_run(tmp_path) -> None:
    marker = tmp_path / "ran"
    source = (
        f'import pathlib\npathlib.Path({str(marker)!r}).write_text("x")\n'
        'PROMPT = "Be brief."\n'
    )

    assert copied(tmp_path, source, 3, 3)[1] == ["Be brief."]
    assert not marker.exists()


# What the text can't be read from, or shouldn't be


def _submit(
    root: Path, destination: Path, start: int, end: int, quote: str, **options
) -> dict:
    server = contract_tools(destination, source_root=root, **options)
    submit = next(tool for tool in server.tools if tool.name == "submit_contract")
    return asyncio.run(
        submit.handler(
            {
                "agent": "support",
                "modality": "chat",
                "real_use_cases": ["a return"],
                "tools": [{"name": "look_up_order", "args": ["order_id"]}],
                "system_prompt_excerpt": quote,
                "system_prompt_from": [
                    {"path": "agent.py", "start_line": start, "end_line": end}
                ],
            }
        )
    )


def _saved_prompt(destination: Path) -> str:
    saved = json.loads((destination / "contract.json").read_text(encoding="utf-8"))
    return saved["system_prompt_excerpt"]


@pytest.mark.parametrize("term", ["1", '"a"'], ids=["numbers", "strings"])
def test_a_long_chain_elsewhere_in_the_file_is_read_past(tmp_path, term) -> None:
    prompt = 'PROMPT = "Answer briefly and never guess an order\'s status."'
    source = f"TOTAL = {' + '.join([term] * 1500)}\n{prompt}\n"
    (tmp_path / "agent.py").write_text(source, encoding="utf-8")
    destination = tmp_path / "out"

    result = _submit(tmp_path, destination, 2, 2, "Answer briefly and never guess")

    assert not result.get("is_error"), result
    assert (
        _saved_prompt(destination)
        == "Answer briefly and never guess an order's status."
    )


@pytest.mark.parametrize("failing", ["python_tree", "plain_strings", "prompt_text"])
def test_a_file_the_text_cant_be_read_from_keeps_the_lines_as_written(
    tmp_path, monkeypatch, failing
) -> None:
    from fi.alk.harness import prompt_text

    def fails(*args, **kwargs):
        raise RecursionError("maximum recursion depth exceeded")

    monkeypatch.setattr(prompt_text, failing, fails)
    written = 'PROMPT = "Answer briefly and never guess an order\'s status."'
    (tmp_path / "agent.py").write_text(written + "\n", encoding="utf-8")
    destination = tmp_path / "out"

    # Checked in this process, where the stand-in that fails is.
    result = _submit(
        tmp_path,
        destination,
        1,
        1,
        "Answer briefly and never guess",
        save_checks="thread",
    )

    assert not result.get("is_error"), result
    assert _saved_prompt(destination) == written


@pytest.mark.parametrize(
    "escape",
    [
        "\\x00",
        "\\x1b",
        "\\x7f",
        "\\x85",
        "\\u202e",
        "\\u2066",
        "\\u200f",
        "\\ud800",
        "\\r",
    ],
    ids=[
        "nul",
        "escape",
        "delete",
        "c1-next-line",
        "right-to-left-override",
        "isolate",
        "right-to-left-mark",
        "lone-surrogate",
        "carriage-return",
    ],
)
def test_a_control_character_keeps_the_lines_as_written(tmp_path, escape) -> None:
    source = f'PROMPT = "Be brief.{escape}Be kind."\n'

    excerpt, as_text = copied(tmp_path, source, 1, 1)

    assert as_text == []
    assert excerpt == as_written(source, 1, 1)


@pytest.mark.parametrize(
    "escape",
    [
        "\\U000e0041",
        "\\U000e0000",
        "\\U000e007f",
        "\\u200b",
        "\\u2060",
        "\\u2063",
        "\\ufeff",
        "\\u2028",
        "\\u2029",
        "\\u180e",
        "\\u206a",
        "\\ufff9",
    ],
    ids=[
        "tag-letter",
        "tag-block-first",
        "tag-block-last",
        "zero-width-space",
        "word-joiner",
        "invisible-separator",
        "byte-order-mark",
        "line-separator",
        "paragraph-separator",
        "mongolian-vowel-separator",
        "deprecated-format-control",
        "interlinear-annotation",
    ],
)
def test_a_character_that_shows_as_nothing_keeps_the_lines_as_written(
    tmp_path, escape
) -> None:
    source = f'PROMPT = "Be brief.{escape}Be kind."\n'

    excerpt, as_text = copied(tmp_path, source, 1, 1)

    assert as_text == []
    assert excerpt == as_written(source, 1, 1)


@pytest.mark.parametrize(
    ("written", "text"),
    [
        ('"Be brief. Be kind."', "Be brief. Be kind."),
        # An emoji sequence joined with a zero-width joiner, and one with a variation selector.
        (
            '"Hi \\U0001f469\\u200d\\U0001f4bb and \\u2764\\ufe0f"',
            "Hi \U0001f469\u200d\U0001f4bb and \u2764\ufe0f",
        ),
        # Hindi with a joiner and a non-joiner after a virama.
        (
            '"\\u0915\\u094d\\u200d\\u0937 \\u0915\\u094d\\u200c\\u0937"',
            "\u0915\u094d\u200d\u0937 \u0915\u094d\u200c\u0937",
        ),
        # Persian, where a non-joiner is part of ordinary spelling.
        (
            '"\\u0645\\u06cc\\u200c\\u062e\\u0648\\u0627\\u0647\\u0645"',
            "\u0645\u06cc\u200c\u062e\u0648\u0627\u0647\u0645",
        ),
        (
            '"\u0645\u0631\u062d\u0628\u0627 \u4f60\u597d \u3053\u3093\u306b\u3061\u306f"',
            "\u0645\u0631\u062d\u0628\u0627 \u4f60\u597d \u3053\u3093\u306b\u3061\u306f",
        ),
        ('"co\\u00adoperate"', "co\u00adoperate"),
    ],
    ids=[
        "ordinary",
        "emoji-joined",
        "hindi-joiners",
        "persian-non-joiner",
        "arabic-chinese-japanese",
        "soft-hyphen",
    ],
)
def test_text_that_needs_its_joiners_is_still_text(tmp_path, written, text) -> None:
    assert copied(tmp_path, f"PROMPT = {written}\n", 1, 1)[1] == [text]


def test_a_tab_and_a_line_break_are_text(tmp_path) -> None:
    source = 'PROMPT = "Be brief.\\tBe kind.\\nBe quick."\n'

    assert copied(tmp_path, source, 1, 1)[1] == ["Be brief.\tBe kind.\nBe quick."]


def test_a_file_is_walked_once_for_all_the_parts_it_holds(
    tmp_path, monkeypatch
) -> None:
    from fi.alk.harness import prompt_text

    walks: list[object] = []
    real = prompt_text._plain_strings
    monkeypatch.setattr(
        prompt_text,
        "_plain_strings",
        lambda tree, *args, **kwargs: walks.append(tree)
        or real(tree, *args, **kwargs),
    )
    (tmp_path / "persona.py").write_text(
        "".join(f'P{number} = "Part {number}."\n' for number in range(50)),
        encoding="utf-8",
    )
    contract = AgentContract(
        agent="a",
        system_prompt_excerpt="quoted",
        system_prompt_from=[
            PromptSource(path="persona.py", start_line=line, end_line=line)
            for line in range(1, 51)
        ],
    )
    as_text: list[str] = []

    assert _copy_prompt(contract, tmp_path, as_text=as_text) == []
    assert as_text == ["\n\n".join(f"Part {number}." for number in range(50))]
    assert len(walks) == 1


@pytest.mark.parametrize(
    "line",
    [
        r"Say \"hi\" and stop.",
        r"A tab:\tdone.",
        r"Use \\n for breaks.",
        "This line goes on \\",
    ],
    ids=["quote", "tab", "backslash", "continuation"],
)
def test_lines_inside_a_string_stay_as_written_when_an_escape_changes_them(
    tmp_path, line
) -> None:
    source = f'PROMPT = """\n{line}\nLast.\n"""\n'

    excerpt, as_text = copied(tmp_path, source, 2, 3)

    assert as_text == []
    assert excerpt == as_written(source, 2, 3)


def test_lines_inside_a_raw_string_are_its_text_backslashes_and_all(tmp_path) -> None:
    source = 'PROMPT = r"""\nUse \\n for breaks.\nLast.\n"""\n'

    assert copied(tmp_path, source, 2, 3)[1] == [as_written(source, 2, 3)]


def test_lines_inside_strings_joined_over_lines_stay_as_written(tmp_path) -> None:
    source = 'PROMPT = (\n    "first "\n    "second "\n    "third"\n)\n'

    assert copied(tmp_path, source, 3, 3)[1] == []


def test_a_long_string_is_tokenized_once_for_all_the_parts_inside_it(
    tmp_path, monkeypatch
) -> None:
    from fi.alk.harness import prompt_text

    reads: list[object] = []
    real = prompt_text.tokenize.generate_tokens
    monkeypatch.setattr(
        prompt_text.tokenize,
        "generate_tokens",
        lambda readline: reads.append(readline) or real(readline),
    )
    body = "".join(f"Part {number}.\n" for number in range(50))
    (tmp_path / "persona.py").write_text(f'PROMPT = """\n{body}"""\n', encoding="utf-8")
    contract = AgentContract(
        agent="a",
        system_prompt_excerpt="quoted",
        system_prompt_from=[
            PromptSource(path="persona.py", start_line=line, end_line=line)
            for line in range(2, 52)
        ],
    )
    as_text: list[str] = []

    assert _copy_prompt(contract, tmp_path, as_text=as_text) == []
    assert as_text == ["\n\n".join(f"Part {number}." for number in range(50))]
    assert len(reads) == 1


def test_lines_that_never_held_the_quote_do_not_replace_it_with_their_text(
    tmp_path,
) -> None:
    (tmp_path / "agent.py").write_text(
        'PROMPT = "Answer in one short sentence, politely."\n', encoding="utf-8"
    )
    quote = "You are a travel planner who books flights."
    destination = tmp_path / "out"
    server = contract_tools(destination, source_root=tmp_path)
    submit = next(tool for tool in server.tools if tool.name == "submit_contract")
    call = {
        "agent": "support",
        "modality": "chat",
        "real_use_cases": ["a return"],
        "hard_constraints": ["Never guess."],
        "tools": [{"name": "look_up_order", "args": ["order_id"]}],
        "system_prompt_excerpt": quote,
        "system_prompt_from": [{"path": "agent.py", "start_line": 1, "end_line": 1}],
    }
    results = []
    for _ in range(4):
        results.append(asyncio.run(submit.handler(dict(call))))
        if not results[-1].get("is_error"):
            break

    assert not results[-1].get("is_error"), results
    assert len(results) > 1, "the first call is sent back for the mismatch"
    assert _saved_prompt(destination) == quote


# A prompt in named parts: each part keeps its own copy, as text once the quote is confirmed

_PERSONA = "Answer every customer briefly and politely."
_RULES = "Never guess an order's status; look it up first."


def _save_in_parts(tmp_path: Path, quote: str) -> dict:
    (tmp_path / "persona.py").write_text(f"PERSONA = {_PERSONA!r}\n", encoding="utf-8")
    (tmp_path / "rules.py").write_text(f"RULES = {_RULES!r}\n", encoding="utf-8")
    destination = tmp_path / "out"
    server = contract_tools(destination, source_root=tmp_path)
    submit = next(tool for tool in server.tools if tool.name == "submit_contract")
    call = {
        "agent": "support",
        "modality": "chat",
        "real_use_cases": ["a return"],
        "hard_constraints": ["Never guess."],
        "tools": [{"name": "look_up_order", "args": ["order_id"]}],
        "system_prompt_excerpt": quote,
        "system_prompt_from": [
            {"path": "persona.py", "start_line": 1, "end_line": 1, "label": "persona"},
            {"path": "rules.py", "start_line": 1, "end_line": 1, "label": "rules"},
        ],
    }
    for _ in range(4):
        result = asyncio.run(submit.handler(dict(call)))
        if not result.get("is_error"):
            break
    assert not result.get("is_error"), result
    return json.loads((destination / "contract.json").read_text(encoding="utf-8"))


def test_a_confirmed_prompt_in_parts_keeps_each_parts_text(tmp_path) -> None:
    saved = _save_in_parts(tmp_path, _PERSONA)

    assert saved["system_prompt_excerpt"] == f"{_PERSONA}\n\n{_RULES}"
    assert [part["text"] for part in saved["system_prompt_from"]] == [_PERSONA, _RULES]


def test_parts_that_never_held_the_quote_keep_their_lines_as_written(tmp_path) -> None:
    saved = _save_in_parts(tmp_path, "You are a travel planner who books flights.")

    unconfirmed = saved.get("unconfirmed_prompt_from") or []
    assert [part["path"] for part in unconfirmed] == ["persona.py", "rules.py"]
    # Never their text: nobody confirmed these lines are the prompt.
    assert [part.get("text", "") for part in unconfirmed] == [
        f"PERSONA = {_PERSONA!r}",
        f"RULES = {_RULES!r}",
    ]


# What is saved beside the name it is given to, and what is only known when the agent runs


def _save_files(
    tmp_path: Path, files: dict[str, str], quote: str, label: bool
) -> tuple:
    """A save naming the first line of each file as a part of the prompt (labelled, so each part
    keeps its own copy); the contract as saved, as text, and the agent document built from it."""
    for name, source in files.items():
        (tmp_path / name).write_text(source, encoding="utf-8")
    destination = tmp_path / "out"
    server = contract_tools(destination, source_root=tmp_path)
    submit = next(tool for tool in server.tools if tool.name == "submit_contract")
    call = {
        "agent": "support",
        "modality": "chat",
        "real_use_cases": ["a return"],
        "hard_constraints": ["Never guess."],
        "tools": [{"name": "look_up_order", "args": ["order_id"]}],
        "system_prompt_excerpt": quote,
        "system_prompt_from": [
            {
                "path": name,
                "start_line": 1,
                "end_line": 1,
                **({"label": name.split(".")[0]} if label else {}),
            }
            for name in files
        ],
    }
    for _ in range(4):
        result = asyncio.run(submit.handler(dict(call)))
        if not result.get("is_error"):
            break
    assert not result.get("is_error"), result
    raw = (destination / "contract.json").read_text(encoding="utf-8")
    return json.loads(raw), raw, build_authored_agent(json.loads(raw))


def test_a_value_masked_beside_its_name_is_never_saved_as_bare_text(tmp_path) -> None:
    secret = "blue-hunter-42"

    saved, raw, agent = _save_files(
        tmp_path,
        {
            "persona.py": 'BASE = "You are the door agent."\n',
            "door.py": f'DOOR_PASSWORD = "{secret}"\n',
        },
        "You are the door agent.",
        label=True,
    )

    assert secret not in raw
    assert secret not in json.dumps(agent)
    # The prompt is kept as the lines are written, as it is when any part is masked.
    assert saved["system_prompt_excerpt"].startswith('BASE = "You are')


@pytest.mark.parametrize(
    ("source", "start", "end"),
    [
        pytest.param(
            'P = ("Hello {user}. Be brief.").format(user=u)\n', 1, 1, id="format"
        ),
        pytest.param(
            'P = (\n    "Greet NAME politely."\n).replace("NAME", name)\n',
            2,
            2,
            id="replace",
        ),
        pytest.param(
            'P = (\n    "Be brief. "\n    + EXTRA\n)\n', 2, 2, id="joined-to-a-name"
        ),
        pytest.param(
            'P = """\nHello {user}.\nBe brief.\n""".format(user=u)\n',
            2,
            3,
            id="inside-format",
        ),
        pytest.param('P = "Hello %s. Be brief." % name\n', 1, 1, id="percent"),
        pytest.param(
            'P = dedent("Be brief and kind to everyone.")\n', 1, 1, id="call-argument"
        ),
    ],
)
def test_text_that_code_just_outside_the_lines_changes_stays_as_written(
    tmp_path, source, start, end
) -> None:
    excerpt, as_text = copied(tmp_path, source, start, end)

    assert as_text == []
    assert excerpt == as_written(source, start, end)


@pytest.mark.parametrize(
    ("source", "start", "end", "text"),
    [
        pytest.param(
            'P = ("Be brief. "\n     "Be kind.")\n',
            1,
            2,
            "Be brief. Be kind.",
            id="side-by-side",
        ),
        pytest.param(
            'agent = Agent(\n    model,\n    instructions="Be brief.",\n)\n',
            3,
            3,
            "Be brief.",
            id="keyword",
        ),
    ],
)
def test_text_given_to_a_name_or_a_keyword_is_still_text(
    tmp_path, source, start, end, text
) -> None:
    assert copied(tmp_path, source, start, end)[1] == [text]


@pytest.mark.parametrize(
    "text",
    [
        pytest.param('Tone: "Speak kindly to every customer."', id="a-key-and-a-quote"),
        pytest.param('greeting = "You are the door agent."', id="an-assignment"),
    ],
)
def test_a_prompt_saved_as_text_reaches_the_agent_document_whole(
    tmp_path, text
) -> None:
    saved, _, agent = _save_files(
        tmp_path, {"agent.py": f"PROMPT = {text!r}\n"}, text, label=False
    )

    assert saved["system_prompt_excerpt"] == text
    assert agent["behaviour"][0]["instructions"] == text


# A prompt in a file that is not Python is kept as the lines are written, so the agent document
# still unwraps its key or its block as it does for any such file


@pytest.mark.parametrize(
    ("name", "source", "start", "end", "quote", "instructions"),
    [
        pytest.param(
            "prompts.yaml",
            'instruction: "You are a billing helper."\n',
            1,
            1,
            'instruction: "You are a billing helper."',
            "You are a billing helper.",
            id="a-yaml-key-and-a-quote",
        ),
        pytest.param(
            "prompts.yaml",
            "instructions: |\n  You help with bills.\n  Be brief.\n",
            1,
            3,
            "instructions: |\n  You help with bills.\n  Be brief.",
            "You help with bills.\nBe brief.",
            id="a-yaml-block",
        ),
    ],
)
def test_a_yaml_prompt_saved_through_the_contract_is_still_unwrapped(
    tmp_path, name, source, start, end, quote, instructions
) -> None:
    (tmp_path / name).write_text(source, encoding="utf-8")
    destination = tmp_path / "out"
    server = contract_tools(destination, source_root=tmp_path)
    submit = next(tool for tool in server.tools if tool.name == "submit_contract")
    call = {
        "agent": "support",
        "modality": "chat",
        "real_use_cases": ["a bill"],
        "hard_constraints": ["Never guess."],
        "tools": [{"name": "look_up_bill", "args": ["bill_id"]}],
        "system_prompt_excerpt": quote,
        "system_prompt_from": [{"path": name, "start_line": start, "end_line": end}],
    }
    for _ in range(4):
        result = asyncio.run(submit.handler(dict(call)))
        if not result.get("is_error"):
            break
    assert not result.get("is_error"), result
    saved = json.loads((destination / "contract.json").read_text(encoding="utf-8"))
    assert not saved.get("system_prompt_is_text")
    assert build_authored_agent(saved)["behaviour"][0]["instructions"] == instructions


@pytest.mark.parametrize(
    ("source", "start", "end"),
    [
        pytest.param('P = (\n    "Hello. Be brief."\n)[:5]\n', 2, 2, id="sliced"),
        pytest.param(
            'P = (\n    "Hello {user}."\n    if short else\n    "Hi {user}."\n).format(user=u)\n',
            2,
            2,
            id="either-of-two-then-format",
        ),
        pytest.param(
            'P = ("Hello {user}." or FALLBACK).format(user=u)\n',
            1,
            1,
            id="or-then-format",
        ),
    ],
)
def test_text_that_is_sliced_or_chosen_then_changed_stays_as_written(
    tmp_path, source, start, end
) -> None:
    excerpt, as_text = copied(tmp_path, source, start, end)

    assert as_text == []
    assert excerpt == as_written(source, start, end)


def test_fstring_prompt_and_rules_resolve_env_default_placeholders(tmp_path) -> None:
    source = (
        "import os\n"
        'TEAM_SLUG = os.environ.get("DEFAULT_TEAM_SLUG", "ENG")\n'
        'SYSTEM = f"Find the team with list_teams (use the {TEAM_SLUG} team)."\n'
    )
    (tmp_path / "graph.py").write_text(source, encoding="utf-8", newline="")
    raw_rule = (
        "Find the team with list_teams (use the {TEAM_SLUG} team unless told otherwise)."
    )
    resolved_rule = (
        "Find the team with list_teams (use the ENG team unless told otherwise)."
    )
    contract = AgentContract(
        agent="ticket_writer",
        system_prompt_excerpt="quoted",
        system_prompt_from=[PromptSource(path="graph.py", start_line=3, end_line=3)],
        hard_constraints=[raw_rule],
        rule_sources=[
            RuleSource(rule=raw_rule, file="graph.py", quote="use the {TEAM_SLUG} team")
        ],
    )
    as_text: list[str] = []
    assert _copy_prompt(contract, tmp_path, as_text=as_text) == []
    assert as_text == ["Find the team with list_teams (use the ENG team)."]
    assert contract.hard_constraints == [resolved_rule]
    matched = contract.rule_source(resolved_rule)
    assert matched is not None
    assert matched.file == "graph.py"


def test_env_values_override_code_default_including_empty_string(tmp_path) -> None:
    source = (
        "import os\n"
        'TEAM_SLUG = os.getenv("DEFAULT_TEAM_SLUG", default="ENG")\n'
        'SYSTEM = f"Use the {TEAM_SLUG} team."\n'
    )
    (tmp_path / "graph.py").write_text(source, encoding="utf-8", newline="")
    for env_val, expected in [("CORE", "Use the CORE team."), ("", "Use the  team.")]:
        contract = AgentContract(
            agent="ticket_writer",
            system_prompt_excerpt="quoted",
            system_prompt_from=[PromptSource(path="graph.py", start_line=3, end_line=3)],
            hard_constraints=["Use the {TEAM_SLUG} team."],
        )
        as_text: list[str] = []
        assert (
            _copy_prompt(
                contract,
                tmp_path,
                as_text=as_text,
                env_values={"DEFAULT_TEAM_SLUG": env_val},
            )
            == []
        )
        assert as_text == [expected]
        assert contract.hard_constraints == [expected]

    or_source = (
        "import os\n"
        'TEAM_SLUG = os.getenv("DEFAULT_TEAM_SLUG") or "ENG"\n'
        'SYSTEM = f"Use the {TEAM_SLUG} team."\n'
    )
    (tmp_path / "or_graph.py").write_text(or_source, encoding="utf-8", newline="")
    or_contract = AgentContract(
        agent="ticket_writer",
        system_prompt_excerpt="quoted",
        system_prompt_from=[PromptSource(path="or_graph.py", start_line=3, end_line=3)],
        hard_constraints=["Use the {TEAM_SLUG} team."],
    )
    or_text: list[str] = []
    assert (
        _copy_prompt(
            or_contract,
            tmp_path,
            as_text=or_text,
            env_values={"DEFAULT_TEAM_SLUG": ""},
        )
        == []
    )
    assert or_text == ["Use the ENG team."]
    assert or_contract.hard_constraints == ["Use the ENG team."]


def test_unset_env_without_default_rewrites_rule_placeholder_to_env_name(
    tmp_path,
) -> None:
    source = (
        "import os\n"
        'TEAM_SLUG = os.environ.get("DEFAULT_TEAM_SLUG")\n'
        'SYSTEM = f"Use the {TEAM_SLUG} team."\n'
    )
    (tmp_path / "graph.py").write_text(source, encoding="utf-8", newline="")
    contract = AgentContract(
        agent="ticket_writer",
        system_prompt_excerpt="quoted",
        system_prompt_from=[PromptSource(path="graph.py", start_line=3, end_line=3)],
        hard_constraints=["Use the {TEAM_SLUG} team."],
    )
    as_text: list[str] = []
    assert _copy_prompt(contract, tmp_path, as_text=as_text) == []
    assert as_text == []
    assert contract.hard_constraints == ["Use the value set by DEFAULT_TEAM_SLUG team."]


@pytest.mark.parametrize(
    ("binding_line", "expected"),
    [
        pytest.param('TEAM_SLUG = "OPS"', "Use OPS.", id="static-constant"),
        pytest.param(
            'TEAM_SLUG = os.getenv("DEFAULT_TEAM_SLUG") or "ENG"',
            "Use ENG.",
            id="or-fallback",
        ),
    ],
)
def test_static_constant_and_or_fallback_resolve_placeholders(
    tmp_path, binding_line: str, expected: str
) -> None:
    source = f'import os\n{binding_line}\nSYSTEM = f"Use {{TEAM_SLUG}}."\n'
    assert copied(tmp_path, source, 3, 3, name="graph.py")[1] == [expected]


@pytest.mark.parametrize(
    ("source", "start", "end"),
    [
        pytest.param(
            'TEAM_SLUG = "ENG"\nif flag:\n    TEAM_SLUG = "OPS"\nSYSTEM = f"Use {TEAM_SLUG}."\n',
            4,
            4,
            id="conditional-reassign",
        ),
        pytest.param(
            'TEAM_SLUG = "ENG"\nTEAM_SLUG += "2"\nSYSTEM = f"Use {TEAM_SLUG}."\n',
            3,
            3,
            id="augmented-assign",
        ),
        pytest.param(
            'TEAM_SLUG, OTHER = "ENG", "OPS"\nSYSTEM = f"Use {TEAM_SLUG}."\n',
            2,
            2,
            id="tuple-unpack",
        ),
        pytest.param(
            'try:\n    TEAM_SLUG = "ENG"\nexcept Exception:\n    pass\nSYSTEM = f"Use {TEAM_SLUG}."\n',
            5,
            5,
            id="try-block-binding",
        ),
        pytest.param(
            'TEAM_SLUG = "ENG"\ndef build(TEAM_SLUG):\n    PROMPT = f"Use {TEAM_SLUG}."\n',
            3,
            3,
            id="param-shadow",
        ),
        pytest.param(
            'TEAM_SLUG = "ENG"\nSYSTEM = f"Use {TEAM_SLUG}."\nTEAM_SLUG = "OPS"\n',
            2,
            2,
            id="later-reassign",
        ),
        pytest.param(
            'TEAM_SLUG = "ENG"\nTEAM_SLUG = compute_team()\nSYSTEM = f"Use {TEAM_SLUG} and {OTHER}."\n',
            3,
            3,
            id="dynamic-reassign",
        ),
        pytest.param(
            'from config import *\nTEAM_SLUG = "ENG"\nSYSTEM = f"Use {TEAM_SLUG}."\n',
            3,
            3,
            id="star-import",
        ),
        pytest.param(
            'TEAM_SLUG = "ENG"\nmatch x:\n    case TEAM_SLUG:\n        pass\nSYSTEM = f"Use {TEAM_SLUG}."\n',
            5,
            5,
            id="match-capture",
        ),
        pytest.param(
            'TEAM_SLUG = "ENG"\n_ = [TEAM_SLUG := "OPS" for _ in range(1)]\nSYSTEM = f"Use {TEAM_SLUG}."\n',
            3,
            3,
            id="comprehension-walrus",
        ),
        pytest.param(
            'TEAM_SLUG = "ENG"\nfn = lambda: (\n    (TEAM_SLUG := "OPS"),\n    f"Use {TEAM_SLUG}.",\n)\n',
            4,
            4,
            id="lambda-walrus",
        ),
    ],
)
def test_non_single_or_shadowed_bindings_stay_unresolved(
    tmp_path, source: str, start: int, end: int
) -> None:
    (tmp_path / "graph.py").write_text(source, encoding="utf-8", newline="")
    raw_rule = "Use {TEAM_SLUG}."
    contract = AgentContract(
        agent="ticket_writer",
        system_prompt_excerpt="quoted",
        system_prompt_from=[
            PromptSource(path="graph.py", start_line=start, end_line=end)
        ],
        hard_constraints=[raw_rule],
        rule_sources=[RuleSource(rule=raw_rule, file="graph.py", quote=raw_rule)],
    )
    as_text: list[str] = []
    assert _copy_prompt(contract, tmp_path, as_text=as_text) == []
    assert as_text == []
    assert contract.system_prompt_excerpt == as_written(source, start, end)
    assert contract.hard_constraints == [raw_rule]
    assert contract.rule_sources[0].rule == raw_rule


def test_rule_placeholders_ignore_unreferenced_module_constants(tmp_path) -> None:
    source = 'TEAM_SLUG = "ENG"\nSYSTEM = "Use {TEAM_SLUG}."\n'
    (tmp_path / "graph.py").write_text(source, encoding="utf-8", newline="")
    raw_rule = "Use {TEAM_SLUG}."
    contract = AgentContract(
        agent="ticket_writer",
        system_prompt_excerpt="quoted",
        system_prompt_from=[PromptSource(path="graph.py", start_line=2, end_line=2)],
        hard_constraints=[raw_rule],
        rule_sources=[RuleSource(rule=raw_rule, file="graph.py", quote=raw_rule)],
    )
    as_text: list[str] = []
    assert _copy_prompt(contract, tmp_path, as_text=as_text) == []
    assert as_text == ["Use {TEAM_SLUG}."]
    assert contract.hard_constraints == [raw_rule]
    assert contract.rule_sources[0].rule == raw_rule


@pytest.mark.parametrize(
    "source",
    [
        pytest.param(
            'import os\nAPI_KEY = os.environ.get("API_KEY", "demo-key")\n'
            'SYSTEM = f"Key {API_KEY}."\n',
            id="credential-named-default",
        ),
        pytest.param(
            'import os\nENDPOINT = os.environ.get("API_ENDPOINT", "https://user:pass@api.example.com")\n'
            'SYSTEM = f"Call {ENDPOINT}."\n',
            id="url-with-credentials-default",
        ),
    ],
)
def test_credential_named_and_redactable_url_defaults_are_not_resolved(
    tmp_path, source: str
) -> None:
    (tmp_path / "graph.py").write_text(source, encoding="utf-8", newline="")
    contract = AgentContract(
        agent="ticket_writer",
        system_prompt_excerpt="quoted",
        system_prompt_from=[PromptSource(path="graph.py", start_line=3, end_line=3)],
        hard_constraints=["Never leak {API_KEY} or {ENDPOINT}."],
    )
    as_text: list[str] = []
    assert _copy_prompt(contract, tmp_path, as_text=as_text) == []
    assert as_text == []
    assert contract.hard_constraints == ["Never leak {API_KEY} or {ENDPOINT}."]


def test_placeholder_expansion_cap_blocks_amplified_prompt(
    tmp_path, monkeypatch
) -> None:
    big = "x" * 10000
    placeholders = "{BIG}" * 120
    source = f'BIG = "{big}"\nSYSTEM = f"{placeholders}"\n'
    (tmp_path / "graph.py").write_text(source, encoding="utf-8", newline="")
    contract = AgentContract(
        agent="ticket_writer",
        system_prompt_excerpt="quoted",
        system_prompt_from=[PromptSource(path="graph.py", start_line=2, end_line=2)],
    )
    as_text: list[str] = []
    assert _copy_prompt(contract, tmp_path, as_text=as_text) == []
    assert as_text == []

    # A `+` chain of under-cap f-strings must stop at the running cap before joining.
    # Call prompt_text.plain_strings directly so tools.py cannot mask a missing chain cap,
    # and assert the 3rd operand is never evaluated.
    sixty = "{BIG}" * 60
    operand = f'f"{sixty}"'
    chain_source = f'BIG = "{big}"\nSYSTEM = {operand} + {operand} + {operand}\n'
    chain_lines = chain_source.split("\n")
    chain_tree = prompt_text_mod.python_tree(chain_lines)
    assert chain_tree is not None
    evaluated_fstrings: list[ast.JoinedStr] = []
    real_literal_value = prompt_text_mod._literal_value_with_flag

    def spy_literal_value(
        node: ast.expr,
        bindings=None,
        shadowed=frozenset(),
        *,
        max_bytes: int = prompt_text_mod._MAX_RESOLVED_STRING_BYTES,
    ):
        if isinstance(node, ast.JoinedStr):
            evaluated_fstrings.append(node)
        return real_literal_value(node, bindings, shadowed, max_bytes=max_bytes)

    monkeypatch.setattr(prompt_text_mod, "_literal_value_with_flag", spy_literal_value)
    strings = prompt_text_mod.plain_strings(chain_tree)
    assert prompt_text_mod.prompt_text(chain_lines, 2, 2, strings) is None
    assert len(evaluated_fstrings) == 2

    # Resolved expansion across parts exceeding 1 MiB falls back to lines as written
    # without failing the save when raw excerpts stay within 1 MiB.
    ninety = "{BIG}" * 90
    part_source = f'BIG = "{big}"\nSYSTEM = f"{ninety}"\n'
    (tmp_path / "part.py").write_text(part_source, encoding="utf-8", newline="")
    (tmp_path / "extra.txt").write_text("y" * 200000, encoding="utf-8", newline="")
    multi_contract = AgentContract(
        agent="ticket_writer",
        system_prompt_excerpt="quoted",
        system_prompt_from=[
            PromptSource(path="part.py", start_line=2, end_line=2),
            PromptSource(path="extra.txt", start_line=1, end_line=1),
        ],
    )
    multi_text: list[str] = []
    assert _copy_prompt(multi_contract, tmp_path, as_text=multi_text) == []
    assert multi_text == []


def test_resolve_placeholders_stops_early_when_cap_exceeded() -> None:
    class CountingBindings(Mapping[str, StaticBinding]):
        def __init__(self, data: dict[str, StaticBinding]) -> None:
            self._data = data
            self.lookups = 0

        def __getitem__(self, key: str) -> StaticBinding:
            self.lookups += 1
            return self._data[key]

        def __iter__(self):
            return iter(self._data)

        def __len__(self) -> int:
            return len(self._data)

    big = "x" * 100_000
    amplified = "{BIG}" * 2000
    bindings = CountingBindings({"BIG": StaticBinding(big, None)})
    assert prompt_text_mod.resolve_placeholders([amplified], bindings) == [amplified]
    assert bindings.lookups == 11

    ten = "{BIG}" * 10
    total_bindings = CountingBindings({"BIG": StaticBinding(big, None)})
    assert prompt_text_mod.resolve_placeholders([ten, amplified], total_bindings) == [
        big * 10,
        amplified,
    ]
    assert total_bindings.lookups == 11


def test_cross_file_rule_scope_excludes_runtime_and_non_python_placeholders(
    tmp_path, monkeypatch
) -> None:
    (tmp_path / "a.py").write_text(
        'TEAM_SLUG = "ENG"\nA = f"Use {TEAM_SLUG}."\nA2 = f"Confirm {TEAM_SLUG}."\n',
        encoding="utf-8",
        newline="",
    )
    (tmp_path / "b.py").write_text(
        'TEAM_SLUG = compute()\nB = f"Escalate to {TEAM_SLUG}."\n',
        encoding="utf-8",
        newline="",
    )
    (tmp_path / "c.py").write_text(
        'OTHER = "OPS"\nTEAM_SLUG = compute()\nC = f"Use {OTHER} and {TEAM_SLUG}."\n',
        encoding="utf-8",
        newline="",
    )
    (tmp_path / "notes.md").write_text(
        "Escalate to {TEAM_SLUG}.\nBe concise.\n",
        encoding="utf-8",
        newline="",
    )

    # 1. Runtime-only binding in a second .py file with no static bindings excludes the name.
    raw_rule = "Escalate to {TEAM_SLUG}."
    contract = AgentContract(
        agent="ticket_writer",
        system_prompt_excerpt="quoted",
        system_prompt_from=[
            PromptSource(path="a.py", start_line=2, end_line=2),
            PromptSource(path="b.py", start_line=2, end_line=2),
        ],
        hard_constraints=[raw_rule],
        rule_sources=[RuleSource(rule=raw_rule, file="b.py", quote=raw_rule)],
    )
    assert _copy_prompt(contract, tmp_path, as_text=[]) == []
    assert contract.hard_constraints == [raw_rule]
    assert contract.rule_sources[0].rule == raw_rule

    # 2. A file with other static bindings still excludes its own unresolved f-string name.
    mixed_contract = AgentContract(
        agent="ticket_writer",
        system_prompt_excerpt="quoted",
        system_prompt_from=[
            PromptSource(path="a.py", start_line=2, end_line=2),
            PromptSource(path="c.py", start_line=3, end_line=3),
        ],
        hard_constraints=["Use {OTHER} and {TEAM_SLUG}."],
    )
    assert _copy_prompt(mixed_contract, tmp_path, as_text=[]) == []
    assert mixed_contract.hard_constraints == ["Use OPS and {TEAM_SLUG}."]

    # 3. A cited non-.py part excludes placeholder names it contains, but not unrelated ones.
    md_conflict = AgentContract(
        agent="ticket_writer",
        system_prompt_excerpt="quoted",
        system_prompt_from=[
            PromptSource(path="a.py", start_line=2, end_line=2),
            PromptSource(path="notes.md", start_line=1, end_line=1),
        ],
        hard_constraints=[raw_rule],
    )
    assert _copy_prompt(md_conflict, tmp_path, as_text=[]) == []
    assert md_conflict.hard_constraints == [raw_rule]

    md_unrelated = AgentContract(
        agent="ticket_writer",
        system_prompt_excerpt="quoted",
        system_prompt_from=[
            PromptSource(path="a.py", start_line=2, end_line=2),
            PromptSource(path="notes.md", start_line=2, end_line=2),
        ],
        hard_constraints=["Use {TEAM_SLUG}."],
    )
    assert _copy_prompt(md_unrelated, tmp_path, as_text=[]) == []
    assert md_unrelated.hard_constraints == ["Use ENG."]

    # 4. Conservative exclusion branches in cited .py files: .format templates,
    #    {NAME!r} conversions, format specs / expressions, and unparseable .py files.
    conservative_files = {
        "fmt.py": (
            'TEAM_SLUG = "ENG"\nT = "Escalate to {TEAM_SLUG}.".format(TEAM_SLUG=compute())\n',
            2,
        ),
        "conv.py": ('TEAM_SLUG = "ENG"\nR = f"Escalate to {TEAM_SLUG!r}."\n', 2),
        "spec.py": ('TEAM_SLUG = "ENG"\nS = f"Escalate to {TEAM_SLUG:>5}."\n', 2),
        "expr.py": ('TEAM_SLUG = "ENG"\nE = f"Escalate to {TEAM_SLUG.lower()}."\n', 2),
        "broken.py": ('def (:\n    "Escalate to {TEAM_SLUG}."\n', 2),
    }
    for filename, (content, line_no) in conservative_files.items():
        (tmp_path / filename).write_text(content, encoding="utf-8", newline="")
        branch_contract = AgentContract(
            agent="ticket_writer",
            system_prompt_excerpt="quoted",
            system_prompt_from=[
                PromptSource(path="a.py", start_line=2, end_line=2),
                PromptSource(path=filename, start_line=line_no, end_line=line_no),
            ],
            hard_constraints=[raw_rule],
        )
        assert _copy_prompt(branch_contract, tmp_path, as_text=[]) == []
        assert branch_contract.hard_constraints == [raw_rule], filename

    # 5. Multiple cited parts in one .py file walk the file AST only once.
    calls = 0
    real_cited = prompt_text_mod.cited_fstring_names

    def spy_cited(tree, ranges, bindings):
        nonlocal calls
        calls += 1
        return real_cited(tree, ranges, bindings)

    monkeypatch.setattr(prompt_text_mod, "cited_fstring_names", spy_cited)
    multi_part_same_file = AgentContract(
        agent="ticket_writer",
        system_prompt_excerpt="quoted",
        system_prompt_from=[
            PromptSource(path="a.py", start_line=2, end_line=2),
            PromptSource(path="a.py", start_line=3, end_line=3),
        ],
        hard_constraints=["Use {TEAM_SLUG}."],
    )
    assert _copy_prompt(multi_part_same_file, tmp_path, as_text=[]) == []
    assert multi_part_same_file.hard_constraints == ["Use ENG."]
    assert calls == 1


def test_rule_source_outside_cited_python_parts_stays_unresolved(tmp_path) -> None:
    (tmp_path / "a.py").write_text(
        'TEAM_SLUG = "ENG"\nA = f"Use {TEAM_SLUG}."\n',
        encoding="utf-8",
        newline="",
    )
    (tmp_path / "b.py").write_text(
        'TEAM_SLUG = compute()\nRULE = f"Escalate to {TEAM_SLUG}."\n',
        encoding="utf-8",
        newline="",
    )
    (tmp_path / "policy.md").write_text(
        "Escalate to {TEAM_SLUG}.\n",
        encoding="utf-8",
        newline="",
    )
    (tmp_path / "worker_static.py").write_text(
        'WORKER_TEAM = "OPS"\nW = f"Route to {WORKER_TEAM}."\n',
        encoding="utf-8",
        newline="",
    )
    (tmp_path / "worker_runtime.py").write_text(
        'TEAM_SLUG = compute()\nW = f"Escalate to {TEAM_SLUG}."\n',
        encoding="utf-8",
        newline="",
    )

    # Non-cited b.py and policy.md rule_sources must not borrow a.py's TEAM_SLUG,
    # while a rule sourced from cited a.py resolves normally.
    from_a = "Use {TEAM_SLUG}."
    from_b = "Escalate to {TEAM_SLUG}."
    from_md = "Follow {TEAM_SLUG} policy."
    contract = AgentContract(
        agent="ticket_writer",
        system_prompt_excerpt="quoted",
        system_prompt_from=[PromptSource(path="a.py", start_line=2, end_line=2)],
        hard_constraints=[from_a, from_b, from_md],
        rule_sources=[
            RuleSource(rule=from_a, file="a.py", quote=from_a),
            RuleSource(rule=from_b, file="b.py", quote=from_b),
            RuleSource(rule=from_md, file="policy.md", quote=from_b),
        ],
    )
    assert _copy_prompt(contract, tmp_path, as_text=[]) == []
    assert contract.hard_constraints == ["Use ENG.", from_b, from_md]
    assert [src.rule for src in contract.rule_sources] == ["Use ENG.", from_b, from_md]

    # Worker prompt_from files resolve only their own unshadowed bindings and
    # still exclude runtime bindings across unattributed rules.
    worker_rule = "Route to {WORKER_TEAM}."
    worker_cross = "Use {TEAM_SLUG} in worker."
    worker_contract = AgentContract(
        agent="ticket_writer",
        system_prompt_excerpt="quoted",
        system_prompt_from=[PromptSource(path="a.py", start_line=2, end_line=2)],
        workers=[
            DeclaredWorker(
                id="router",
                prompt_from=[
                    PromptSource(path="worker_static.py", start_line=2, end_line=2)
                ],
            ),
            DeclaredWorker(
                id="escalator",
                prompt_from=[
                    PromptSource(path="worker_runtime.py", start_line=2, end_line=2)
                ],
            ),
        ],
        hard_constraints=[worker_rule, worker_cross, from_b, "Unattributed {TEAM_SLUG}."],
        rule_sources=[
            RuleSource(rule=worker_rule, file="worker_static.py", quote=worker_rule),
            RuleSource(rule=worker_cross, file="worker_static.py", quote=worker_cross),
            RuleSource(rule=from_b, file="worker_runtime.py", quote=from_b),
        ],
    )
    assert _copy_prompt(worker_contract, tmp_path, as_text=[]) == []
    assert worker_contract.hard_constraints == [
        "Route to OPS.",
        worker_cross,
        from_b,
        "Unattributed {TEAM_SLUG}.",
    ]
    assert [src.rule for src in worker_contract.rule_sources] == [
        "Route to OPS.",
        worker_cross,
        from_b,
    ]


def test_submit_contract_saves_resolved_prompt_and_rules_for_env_default(
    tmp_path,
) -> None:
    source = (
        "import os\n"
        'TEAM_SLUG = os.environ.get("DEFAULT_TEAM_SLUG", "ENG")\n'
        'SYSTEM = f"Use the {TEAM_SLUG} team unless told otherwise."\n'
    )
    (tmp_path / "graph.py").write_text(source, encoding="utf-8", newline="")
    (tmp_path / "other.py").write_text(
        'TEAM_SLUG = compute()\nRULE = f"Escalate to {TEAM_SLUG}."\n',
        encoding="utf-8",
        newline="",
    )
    destination = tmp_path / "out"
    server = contract_tools(destination, source_root=tmp_path)
    submit = next(tool for tool in server.tools if tool.name == "submit_contract")

    result = asyncio.run(
        submit.handler(
            {
                "agent": "ticket_writer",
                "modality": "chat",
                "real_use_cases": ["create a ticket"],
                "tools": [{"name": "list_teams", "args": []}],
                "system_prompt_excerpt": "Use the {TEAM_SLUG} team unless told otherwise.",
                "system_prompt_from": [
                    {"path": "graph.py", "start_line": 3, "end_line": 3}
                ],
                "hard_constraints": [
                    "Use the {TEAM_SLUG} team unless told otherwise.",
                    "Escalate to {TEAM_SLUG}.",
                ],
                "rule_sources": [
                    {
                        "rule": "Use the {TEAM_SLUG} team unless told otherwise.",
                        "file": "graph.py",
                        "quote": "Use the {TEAM_SLUG} team unless told otherwise.",
                    },
                    {
                        "rule": "Escalate to {TEAM_SLUG}.",
                        "file": "other.py",
                        "quote": "Escalate to {TEAM_SLUG}.",
                    },
                ],
            }
        )
    )

    assert not result.get("is_error"), result
    saved = json.loads((destination / "contract.json").read_text(encoding="utf-8"))
    assert saved["system_prompt_excerpt"] == "Use the ENG team unless told otherwise."
    assert saved["hard_constraints"] == [
        "Use the ENG team unless told otherwise.",
        "Escalate to {TEAM_SLUG}.",
    ]
    assert [src["rule"] for src in saved["rule_sources"]] == [
        "Use the ENG team unless told otherwise.",
        "Escalate to {TEAM_SLUG}.",
    ]


# ---------------------------------------------------------------------------
# Worker prompt_from static + mixed concatenation extraction
# ---------------------------------------------------------------------------


def test_copy_prompt_extracts_clean_text_for_worker_prompt_from(tmp_path) -> None:
    source = (
        'TEAM_NAME = "Billing & Revenue Operations"\n'
        'LIMIT_DAYS = "90"\n'
        'STATIC_WORKER = f"You serve {TEAM_NAME}."\n'
        'PLUS_CONST_WORKER = TEAM_NAME + " specialist."\n'
        'MIXED_WORKER = (\n'
        '    "You are a senior Billing & Revenue Operations specialist.\\n"\n'
        '    + _load_skill("refund-policy")\n'
        '    + f"\\nAlways check account status and {LIMIT_DAYS}-day credit limits before issuing credits."\n'
        ')\n'
        'ALT_MIXED_WORKER = (\n'
        '    "You are a senior Billing & Revenue Operations specialist.\\n"\n'
        '    + get_skill("refund-policy")\n'
        '    + f"\\nAlways check account status and {LIMIT_DAYS}-day credit limits before issuing credits."\n'
        ')\n'
    )
    (tmp_path / "workers.py").write_text(source, encoding="utf-8", newline="")
    contract = AgentContract(
        agent="ops",
        workers=[
            DeclaredWorker(
                id="static_fstring",
                prompt_from=[PromptSource(path="workers.py", start_line=3, end_line=3)],
            ),
            DeclaredWorker(
                id="plus_const",
                prompt_from=[PromptSource(path="workers.py", start_line=4, end_line=4)],
            ),
            DeclaredWorker(
                id="billing_full",
                prompt_from=[PromptSource(path="workers.py", start_line=5, end_line=9)],
            ),
            DeclaredWorker(
                id="billing_tight",
                prompt_from=[PromptSource(path="workers.py", start_line=6, end_line=8)],
            ),
            DeclaredWorker(
                id="billing_alt",
                prompt_from=[PromptSource(path="workers.py", start_line=10, end_line=14)],
            ),
        ],
    )
    as_text: list[str] = []
    assert _copy_prompt(contract, tmp_path, as_text=as_text) == []
    assert contract.workers[0].instructions == "You serve Billing & Revenue Operations."
    assert contract.workers[1].instructions == "Billing & Revenue Operations specialist."
    expected_mixed = (
        "You are a senior Billing & Revenue Operations specialist.\n"
        "[Dynamic: _load_skill(refund-policy)]\n"
        "Always check account status and 90-day credit limits before issuing credits."
    )
    expected_alt = (
        "You are a senior Billing & Revenue Operations specialist.\n"
        "[Dynamic: get_skill(refund-policy)]\n"
        "Always check account status and 90-day credit limits before issuing credits."
    )
    assert contract.workers[2].instructions == expected_mixed
    assert contract.workers[3].instructions == expected_mixed
    assert contract.workers[4].instructions == expected_alt


def test_copy_prompt_keeps_plain_literal_worker_prompt_as_written_with_dev_hash(
    tmp_path,
) -> None:
    """Plain worker prompt_from copies (literals, indented triple-quoted strings, code-like
    strings, parenthesised literals, bare statements, plain text files, and YAML values) stay
    as written so saved worker.instructions, behaviour text, and setup_hash match dev exactly,
    while prompts built with calls, joins, or + CONST save dedented/stripped resolved text."""
    (tmp_path / "prompts.py").write_text(
        'F = "Hi"\n'
        'class A:\n'
        '    P = """\n'
        '    You are a bot.\n'
        '      Be kind.\n'
        '    """\n'
        'CODE = "x = \'1\'"\n'
        'PAREN = (\n'
        '    "You are a bot. "\n'
        '    "Be kind."\n'
        ')\n'
        '"A."\n'
        '"B."\n'
        'PLUS = "You are a bot. " + "Be brief."\n'
        'FSTR = f"Today is {today}."\n'
        'RULE = "Be kind."\n'
        'DYN_CALL = "You are a bot. " + load_rules("refund")\n'
        'DYN_JOIN = "\\n".join(["Hi.", rules()])\n'
        'DYN_CONST = "Hi " + RULE\n',
        encoding="utf-8",
        newline="",
    )
    (tmp_path / "p.txt").write_text(
        '"Be polite."\n"Never share."\n', encoding="utf-8", newline=""
    )
    (tmp_path / "p.yml").write_text(
        "instructions: |\n  You are a bot.\n  Be kind.\n", encoding="utf-8", newline=""
    )

    plain_cases = [
        (
            "prompts.py",
            1,
            1,
            'F = "Hi"',
            "Hi",
            "sh1:4274069e007363d1f24f57865636f28efb91aa45433976ada795697cfb0cf32f",
        ),
        (
            "prompts.py",
            3,
            6,
            '    P = """\n    You are a bot.\n      Be kind.\n    """',
            "You are a bot.\n  Be kind.",
            "sh1:098faeda0251ec261a2c515afabc9c047ec58fb187b6aedfbccd0b0684c96869",
        ),
        (
            "prompts.py",
            7,
            7,
            'CODE = "x = \'1\'"',
            "x = '1'",
            "sh1:93ab1240437de1325972a485837d5eb4cc2d434b32a63e072805746b60fb1b09",
        ),
        (
            "prompts.py",
            8,
            11,
            'PAREN = (\n    "You are a bot. "\n    "Be kind."\n)',
            "You are a bot. Be kind.",
            "sh1:3951e0119823a2af84bddcbedd1034bba3d976f9d549b10eaa275e55f448082b",
        ),
        (
            "prompts.py",
            12,
            13,
            '"A."\n"B."',
            '"A."\n"B."',
            "sh1:b2bef55c80b0a2f04fcb2e189309813bb809cca6f408d6dd3ace9761e3594948",
        ),
        (
            "prompts.py",
            14,
            14,
            'PLUS = "You are a bot. " + "Be brief."',
            "You are a bot. Be brief.",
            "sh1:29cae643c231c14bbc3abba952cb58613dc82877f3ef74be222f8da2b398d471",
        ),
        (
            "prompts.py",
            15,
            15,
            'FSTR = f"Today is {today}."',
            "Today is {today}.",
            "sh1:d99350d10b5194ed2aeb680465c9d9e064d587c80a023e1fd0206579decfee66",
        ),
        (
            "p.txt",
            1,
            2,
            '"Be polite."\n"Never share."',
            '"Be polite."\n"Never share."',
            "sh1:9a213f58844842c9c372285ba6f619688e962d9105bd8f643e634074ce55f093",
        ),
        (
            "p.yml",
            1,
            3,
            "instructions: |\n  You are a bot.\n  Be kind.",
            "You are a bot.\nBe kind.",
            "sh1:4efe2eb973d005a0c2015a9d509b2f199b8d50ffb3c30bab4ff5908188a457df",
        ),
    ]
    for path, start_line, end_line, expected_saved, expected_unit, expected_hash in plain_cases:
        contract = AgentContract(
            agent="ops",
            workers=[
                DeclaredWorker(
                    id="w",
                    prompt_from=[
                        PromptSource(path=path, start_line=start_line, end_line=end_line)
                    ],
                )
            ],
        )
        assert _copy_prompt(contract, tmp_path, as_text=[]) == []
        assert contract.workers[0].instructions == expected_saved
        agent = build_authored_agent(contract.model_dump(mode="json"))
        assert agent["behaviour"][1]["instructions"] == expected_unit
        assert agent["setup_hash"] == expected_hash

    dynamic_cases = [
        (17, 17, "You are a bot. [Dynamic: load_rules(refund)]"),
        (18, 18, "Hi.\n[Dynamic: rules]"),
        (19, 19, "Hi Be kind."),
    ]
    for start_line, end_line, expected_text in dynamic_cases:
        dynamic_contract = AgentContract(
            agent="ops",
            workers=[
                DeclaredWorker(
                    id="w",
                    prompt_from=[
                        PromptSource(
                            path="prompts.py", start_line=start_line, end_line=end_line
                        )
                    ],
                )
            ],
        )
        assert _copy_prompt(dynamic_contract, tmp_path, as_text=[]) == []
        assert dynamic_contract.workers[0].instructions == expected_text
        dynamic_agent = build_authored_agent(dynamic_contract.model_dump(mode="json"))
        assert dynamic_agent["behaviour"][1]["instructions"] == expected_text

    # Multi-part worker prompt combining an indented triple-quoted part with a dynamic part
    # dedents and strips each resolved part before joining.
    multi_contract = AgentContract(
        agent="ops",
        workers=[
            DeclaredWorker(
                id="w",
                prompt_from=[
                    PromptSource(path="prompts.py", start_line=3, end_line=6),
                    PromptSource(path="prompts.py", start_line=17, end_line=17),
                ],
            )
        ],
    )
    assert _copy_prompt(multi_contract, tmp_path, as_text=[]) == []
    expected_multi = (
        "You are a bot.\n  Be kind.\n\nYou are a bot. [Dynamic: load_rules(refund)]"
    )
    assert multi_contract.workers[0].instructions == expected_multi
    multi_agent = build_authored_agent(multi_contract.model_dump(mode="json"))
    assert multi_agent["behaviour"][1]["instructions"] == expected_multi


def test_copy_prompt_keeps_main_plus_constant_as_written_with_dev_hash(tmp_path) -> None:
    """Main prompts written as text + CONST, CONST + text or A + B stay as written with no as_text and
    exact dev setup_hash (both single-agent and multi-worker), while worker prompt_from
    with + CONST still resolves."""
    (tmp_path / "app.py").write_text(
        'RULES = "Never refund above 100 dollars."\n'
        'SYSTEM_PROMPT = "You are a support bot. " + RULES\n'
        'A = "One. "\n'
        'B = "Two."\n'
        'BOTH = A + B\n'
        'CONST_FIRST = RULES + " Be brief."\n',
        encoding="utf-8",
        newline="",
    )

    main_cases = [
        (
            AgentContract(
                agent="support",
                system_prompt_from=[PromptSource(path="app.py", start_line=2, end_line=2)],
            ),
            'SYSTEM_PROMPT = "You are a support bot. " + RULES',
            "sh1:cd907fb86a6d409f3469c705396aa425be6b535d890215765a0ed4e8c1ce60b9",
        ),
        (
            AgentContract(
                agent="support",
                system_prompt_from=[PromptSource(path="app.py", start_line=5, end_line=5)],
            ),
            "BOTH = A + B",
            "sh1:664f16711f985ad035d9f0a730b6834dd539e248615a2e8e60efce813b94e89e",
        ),
        (
            AgentContract(
                agent="support",
                system_prompt_from=[PromptSource(path="app.py", start_line=6, end_line=6)],
            ),
            'CONST_FIRST = RULES + " Be brief."',
            "sh1:fe0b3fd049478743a2be9dd4f93af1234e50ad5871bc1d89c0668b563064695e",
        ),
        (
            AgentContract(
                agent="support",
                system_prompt_from=[PromptSource(path="app.py", start_line=2, end_line=2)],
                workers=[
                    DeclaredWorker(id="billing", instructions="Handle billing."),
                    DeclaredWorker(id="shipping", instructions="Handle shipping."),
                ],
            ),
            'SYSTEM_PROMPT = "You are a support bot. " + RULES',
            "sh1:14bbb541582ceb7af3e237b8f4fe28c20d33015937e14363c5c601945671454d",
        ),
    ]
    for contract, expected_saved, expected_hash in main_cases:
        as_text: list[str] = []
        assert _copy_prompt(contract, tmp_path, as_text=as_text) == []
        assert contract.system_prompt_excerpt == expected_saved
        assert as_text == []
        agent = build_authored_agent(contract.model_dump(mode="json"))
        assert agent["setup_hash"] == expected_hash

    worker_contract = AgentContract(
        agent="support",
        workers=[
            DeclaredWorker(
                id="w",
                prompt_from=[PromptSource(path="app.py", start_line=2, end_line=2)],
            )
        ],
    )
    assert _copy_prompt(worker_contract, tmp_path, as_text=[]) == []
    assert worker_contract.workers[0].instructions == (
        "You are a support bot. Never refund above 100 dollars."
    )


def test_plain_strings_dynamic_concat_mode_and_control_char_rejection() -> None:
    source = (
        'BILLING_PROMPT = (\n'
        '    "You are a senior Billing & Revenue Operations specialist.\\n"\n'
        '    + _load_skill("refund-policy")\n'
        '    + "\\nAlways check account status and 90-day credit limits before issuing credits."\n'
        ')\n'
        'BAD = "Hi\\x00" + _load_skill("refund-policy")\n'
    )
    lines = source.split("\n")
    tree = prompt_text_mod.python_tree(lines)
    assert tree is not None

    # Default strict mode keeps dynamic call concatenation as None.
    strict = prompt_text_mod.plain_strings(tree)
    assert prompt_text_mod.prompt_text(lines, 1, 5, strict) is None

    # Dynamic concat mode renders the full expression and tight inner lines cleanly.
    dynamic = prompt_text_mod.plain_strings(tree, allow_dynamic_concat=True)
    expected = (
        "You are a senior Billing & Revenue Operations specialist.\n"
        "[Dynamic: _load_skill(refund-policy)]\n"
        "Always check account status and 90-day credit limits before issuing credits."
    )
    assert prompt_text_mod.prompt_text(lines, 1, 5, dynamic) == expected
    assert prompt_text_mod.prompt_text(lines, 2, 4, dynamic) == expected
    # Partial slice inside the + chain must still stay None.
    assert prompt_text_mod.prompt_text(lines, 2, 2, dynamic) is None
    # Control characters are still rejected in dynamic mode.
    assert prompt_text_mod.prompt_text(lines, 6, 6, dynamic) is None


def test_shared_binding_lookup_enforces_shadowing_and_budget_in_dynamic_concat() -> None:
    big = "x" * 10_000
    over_cap_expr = " + ".join(["BIG"] * 110) + ' + get_policy("a")'
    source = (
        f'BIG = "{big}"\n'
        'TEAM = "Ops"\n'
        'def build(TEAM):\n'
        '    prompt = "Team: " + TEAM + get_policy("a")\n'
        f'OVER_CAP = {over_cap_expr}\n'
    )
    lines = source.split("\n")
    tree = prompt_text_mod.python_tree(lines)
    assert tree is not None
    bindings = prompt_text_mod.module_bindings(tree)
    dynamic = prompt_text_mod.plain_strings(
        tree, bindings=bindings, allow_dynamic_concat=True
    )
    # Shadowed TEAM inside build(TEAM) must remain a dynamic reference, not resolve to "Ops".
    assert prompt_text_mod.prompt_text(lines, 4, 4, dynamic) == (
        "Team: [Dynamic: TEAM] [Dynamic: get_policy(a)]"
    )
    # Over-budget binding expansion stops at the shared cap.
    assert prompt_text_mod.prompt_text(lines, 5, 5, dynamic) is None


def test_worker_prompt_masked_beside_secret_name_is_never_saved_as_bare_text(
    tmp_path,
) -> None:
    secret = "blue-hunter-42"
    (tmp_path / "door.py").write_text(
        f'DOOR_PASSWORD = "{secret}"\n', encoding="utf-8", newline=""
    )
    contract = AgentContract(
        agent="a",
        workers=[
            DeclaredWorker(
                id="door",
                prompt_from=[PromptSource(path="door.py", start_line=1, end_line=1)],
            )
        ],
    )
    assert _copy_prompt(contract, tmp_path, as_text=[]) == []
    assert contract.workers[0].instructions == f'DOOR_PASSWORD = "{secret}"'


def test_submit_contract_end_to_end_router_and_worker_prompt_concat(
    tmp_path,
) -> None:
    """End-to-end submit_contract -> saved contract.json -> build_authored_agent
    preserves an explicit router node and cleans mixed worker prompt concatenations."""
    (tmp_path / "graph.py").write_text(
        'BILLING_PROMPT = (\n'
        '    "You are a senior Billing & Revenue Operations specialist.\\n"\n'
        '    + _load_skill("refund-policy")\n'
        '    + "\\nAlways check account status and 90-day credit limits before issuing credits."\n'
        ')\n'
        'INCIDENT_PROMPT = "Handle P1 production incidents."\n'
        'COMPLIANCE_PROMPT = "Review responses for regulatory compliance."\n',
        encoding="utf-8",
        newline="",
    )
    destination = tmp_path / "out"
    server = contract_tools(destination, source_root=tmp_path)
    submit = next(tool for tool in server.tools if tool.name == "submit_contract")
    result = asyncio.run(
        submit.handler(
            {
                "agent": "enterprise_ops",
                "modality": "chat",
                "real_use_cases": ["issue billing credit", "triage outage"],
                "hard_constraints": ["Always check 90-day credit limits."],
                "tools": [
                    {"name": "issue_credit", "args": ["account_id", "amount"]},
                    {"name": "page_oncall", "args": ["service"]},
                    {"name": "log_audit", "args": ["summary"]},
                ],
                "system_prompt_excerpt": (
                    "You are a senior Billing & Revenue Operations specialist."
                ),
                "system_prompt_from": [
                    {"path": "graph.py", "start_line": 1, "end_line": 5},
                    {"path": "graph.py", "start_line": 6, "end_line": 6},
                    {"path": "graph.py", "start_line": 7, "end_line": 7},
                ],
                "workers": [
                    {
                        "id": "supervisor",
                        "name": "supervisor",
                        "tools": [],
                        "transitions": ["billing", "incident"],
                    },
                    {
                        "id": "billing",
                        "name": "billing",
                        "tools": ["issue_credit"],
                        "prompt_from": [
                            {"path": "graph.py", "start_line": 1, "end_line": 5}
                        ],
                        "transitions": ["compliance"],
                    },
                    {
                        "id": "incident",
                        "name": "incident",
                        "tools": ["page_oncall"],
                        "prompt_from": [
                            {"path": "graph.py", "start_line": 6, "end_line": 6}
                        ],
                        "transitions": ["compliance"],
                    },
                    {
                        "id": "compliance",
                        "name": "compliance",
                        "tools": ["log_audit"],
                        "prompt_from": [
                            {"path": "graph.py", "start_line": 7, "end_line": 7}
                        ],
                    },
                ],
            }
        )
    )
    assert not result.get("is_error"), result
    saved = json.loads((destination / "contract.json").read_text(encoding="utf-8"))
    expected_billing = (
        "You are a senior Billing & Revenue Operations specialist.\n"
        "[Dynamic: _load_skill(refund-policy)]\n"
        "Always check account status and 90-day credit limits before issuing credits."
    )
    billing_saved = next(w for w in saved["workers"] if w["id"] == "billing")
    assert billing_saved["instructions"] == expected_billing

    agent = build_authored_agent(saved)
    assert agent["gaps"] == []
    assert [u["id"] for u in agent["behaviour"]] == [
        "supervisor",
        "billing",
        "incident",
        "compliance",
    ]
    assert agent["behaviour"][0]["transitions"] == ["billing", "incident"]
    assert agent["behaviour"][1]["instructions"] == expected_billing
    assert agent["behaviour"][1]["transitions"] == ["compliance"]
    assert agent["behaviour"][2]["instructions"] == "Handle P1 production incidents."
    assert agent["behaviour"][3]["instructions"] == "Review responses for regulatory compliance."
