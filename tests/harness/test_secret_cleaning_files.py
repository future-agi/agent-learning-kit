"""Scenario and sub-goal files: prose is cleaned where each writer saves it, the closed list of
kept-exactly fields is never rewritten, and a credential in one of those is refused at submission."""

from __future__ import annotations

import asyncio
import io
import json
import tarfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from fi.alk.harness.catalogue import (
    Catalogue,
    SubGoal,
    save_catalogue,
    validate_sub_goal,
)
from fi.alk.harness.contract import (
    AgentContract,
    ContractCredentialRefused,
    Runtime,
    write_contract,
)
from fi.alk.harness.scenario import Persona, Scenario, Step, validate_scenario

KEY = "ghp_" + "aB3dE5gH7jK9mN1pQ3sT5vX7zA9cE1gI3kM5"
CHECK = "def check(world, calls):\n    return None\n"


def _scenario(**fields) -> Scenario:
    body = {
        "name": "reset",
        "instruction": f"Ask to reset it; the caller read out {KEY}.",
        "tests": "the reset flow",
        "keywords": [f"token {KEY}", "reset"],
        "persona": Persona(
            name="Ana",
            personality="calm and brief",
            metadata={"verification_token": "RT4821X"},
            scripted_caller={"reset_token": "RT4821X", "new_password": "Blue-Sky-42"},
        ),
        "variables": {"reset_token": "RT4821X"},
        "fixture": {"origin": "seed", "credentials": {"new_password": "Blue-Sky-42"}},
        "solution": [
            Step(
                tool="reset",
                arguments={"reset_token": "RT4821X", "new_password": "Blue-Sky-42"},
                environment_arguments={"reset_token": "RT4821X"},
                fixed={"new_password": "the caller"},
            )
        ],
        "alternatives": [[Step(tool="reset", arguments={"reset_token": "RT4821X"})]],
        "sub_goals": ["reset-done"],
    }
    body.update(fields)
    return Scenario(**body)


def _catalogue() -> Catalogue:
    return Catalogue(
        sub_goals=[
            SubGoal(
                name="reset-done",
                what=f"the reset happened; a note quoted {KEY}",
                check=CHECK + "# reset_token RT4821X\n",
                reference=f"from the caller, who said {KEY}",
            )
        ]
    )


def _assert_cleaned_but_exact(document: dict) -> None:
    assert KEY not in json.dumps(document)
    assert document["persona"]["metadata"] == {"verification_token": "RT4821X"}
    assert document["persona"]["scripted_caller"] == {
        "reset_token": "RT4821X",
        "new_password": "Blue-Sky-42",
    }
    assert document["variables"] == {"reset_token": "RT4821X"}
    assert document["fixture"]["credentials"] == {"new_password": "Blue-Sky-42"}
    step = document["solution"][0]
    assert step["arguments"] == {
        "reset_token": "RT4821X",
        "new_password": "Blue-Sky-42",
    }
    assert step["environment_arguments"] == {"reset_token": "RT4821X"}
    assert step["fixed"] == {"new_password": "the caller"}
    assert document["alternatives"][0][0]["arguments"] == {"reset_token": "RT4821X"}


def test_the_shared_helper_cleans_prose_and_keeps_the_closed_list():
    from fi.alk.harness.folder import clean_scenario_document

    document = _scenario().model_dump()
    document["persona"]["personality"] = f"calm, mentions {KEY}"
    cleaned = clean_scenario_document(document)
    _assert_cleaned_but_exact(cleaned)
    assert "[redacted]" in cleaned["instruction"]
    assert "[redacted]" in cleaned["keywords"][0]
    assert "[redacted]" in cleaned["persona"]["personality"]
    assert KEY in json.dumps(document), "the input is left as it was"
    assert clean_scenario_document(cleaned) == cleaned


def test_the_catalogue_helper_cleans_every_field_but_check():
    from fi.alk.harness.catalogue import clean_catalogue

    cleaned = clean_catalogue(_catalogue().model_dump())
    goal = cleaned["sub_goals"][0]
    assert KEY not in json.dumps(cleaned)
    assert "[redacted]" in goal["what"] and "[redacted]" in goal["reference"]
    assert goal["check"] == CHECK + "# reset_token RT4821X\n"


def test_write_folder_and_the_index_clean_the_scenario_file(tmp_path: Path):
    from fi.alk.harness.folder import read_folder, write_folder, write_index

    scenario = _scenario(instruction="Ask to reset it.")
    root = write_folder(scenario, _catalogue(), tmp_path)
    saved = json.loads((root / "scenario.json").read_text(encoding="utf-8"))
    _assert_cleaned_but_exact(saved)
    index = write_index([scenario], tmp_path)
    _assert_cleaned_but_exact(json.loads(index.read_text(encoding="utf-8"))[0])
    back = read_folder(tmp_path, "reset")
    assert back.solution[0].arguments["new_password"] == "Blue-Sky-42"
    assert back.persona.scripted_caller["reset_token"] == "RT4821X"


def test_save_catalogue_cleans_what_and_keeps_check(tmp_path: Path):
    path = save_catalogue(_catalogue(), tmp_path)
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert KEY not in json.dumps(saved)
    assert saved["sub_goals"][0]["check"] == CHECK + "# reset_token RT4821X\n"


def test_certify_only_pruning_cleans_the_scenarios_it_rewrites(tmp_path: Path):
    from fi.alk.harness.authoring_entrypoint import _prune_suite_to_catalogue

    output = tmp_path / "out"
    folder = output / "scenarios" / "reset"
    (folder / "checks").mkdir(parents=True)
    document = _scenario(instruction="Ask to reset it.").model_dump()
    (folder / "scenario.json").write_text(json.dumps(document), encoding="utf-8")
    (folder / "setup.py").write_text("def setup(world):\n    return None\n")
    (folder / "ready.py").write_text("def ready(world):\n    return None\n")
    (output / "sub_goals.json").write_text(
        Catalogue(
            sub_goals=[SubGoal(name="reset-done", what="x", check=CHECK)]
        ).model_dump_json(),
        encoding="utf-8",
    )
    _prune_suite_to_catalogue(output)
    _assert_cleaned_but_exact(
        json.loads((folder / "scenario.json").read_text(encoding="utf-8"))
    )


def test_sealing_copies_scenarios_cleaned(tmp_path: Path):
    from fi.alk.harness.bundle_author_v2 import _copy_scenarios

    authoring, staging = tmp_path / "authoring", tmp_path / "staging"
    folder = authoring / "scenarios" / "reset"
    folder.mkdir(parents=True)
    staging.mkdir()
    (folder / "scenario.json").write_text(
        json.dumps(_scenario(instruction="Ask to reset it.").model_dump()),
        encoding="utf-8",
    )
    _copy_scenarios(authoring, staging, count=1)
    _assert_cleaned_but_exact(
        json.loads(
            (staging / "scenarios" / "reset" / "scenario.json").read_text(
                encoding="utf-8"
            )
        )
    )


@pytest.mark.parametrize(
    "field,value",
    [
        ("fixture", {"origin": "seed", "url": "https://x.example/api?api_key=abc"}),
        ("variables", {"link": f"/c?sig=abcDEF123%2F&k={KEY}"}),
        ("persona", Persona(name="Ana", metadata={"note": KEY})),
        ("persona", Persona(name="Ana", scripted_caller={"key": KEY})),
        ("solution", [Step(tool="t", arguments={"auth": f"Bearer {KEY}"})]),
        (
            "solution",
            [
                Step(
                    tool="t", environment_arguments={"dsn": "postgres://u:hunter2@db/x"}
                )
            ],
        ),
        ("alternatives", [[Step(tool="t", arguments={"x": KEY})]]),
        ("solution", [Step(tool="t", fixed={"x": KEY})]),
    ],
)
def test_a_credential_in_a_kept_field_is_refused_and_named(field, value):
    scenario = _scenario(**{field: value})
    problems = [
        one
        for one in validate_scenario(scenario, _catalogue(), {})
        if "holds a credential" in one
    ]
    assert len(problems) == 1
    assert problems[0].startswith(field if field != "persona" else "persona.")
    assert KEY not in problems[0]


def test_honest_scenario_data_is_not_refused():
    problems = validate_scenario(_scenario(), _catalogue(), {})
    assert not [one for one in problems if "holds a credential" in one]


def test_a_credential_in_check_code_is_refused_and_a_placeholder_is_not():
    bad = SubGoal(name="g", what="w", check=CHECK + 'password = "hunter2"\n')
    assert any("holds a credential" in one for one in validate_sub_goal(bad))
    good = SubGoal(name="g", what="w", check=CHECK + "password = '$PASSWORD'\n")
    assert not any("holds a credential" in one for one in validate_sub_goal(good))
    keyed = SubGoal(name="g", what="w", check=CHECK + f"# {KEY}\n")
    assert any("holds a credential" in one for one in validate_sub_goal(keyed))


# What the saved file would say differently from the document submitted: the caller is given the
# saved copy, and the folder is named from the name, so each must survive cleaning unchanged.
def _cleaning_problems(scenario: Scenario) -> list[str]:
    return [
        one
        for one in validate_scenario(scenario, _catalogue(), {})
        if "is changed when the scenario is cleaned" in one
    ]


def test_an_instruction_the_cleaner_would_change_is_refused_at_submission():
    scenario = _scenario(
        instruction="Reset your password. New password: Red-Sky-43",
        solution=[
            Step(
                tool="reset",
                arguments={"new_password": "Blue-Sky-42"},
                fixed={"new_password": "caller: says it"},
            )
        ],
    )
    problems = _cleaning_problems(scenario)
    assert len(problems) == 1
    assert problems[0].startswith("instruction ")
    assert "fixture" in problems[0]
    assert "Red-Sky-43" not in problems[0]


@pytest.mark.parametrize(
    "fields,start",
    [
        (
            {"persona": Persona(name="Ana", initial_message="my password: Red-Sky-43")},
            "persona.initial_message ",
        ),
        ({"name": "login token: abc123"}, "name "),
        ({"scenario_key": "login token: abc123"}, "scenario_key "),
        ({"sub_goals": [f"goal {KEY}"]}, "sub_goals "),
    ],
)
def test_the_other_fields_the_run_replays_or_names_by_are_refused_too(fields, start):
    problems = _cleaning_problems(_scenario(instruction="Ask to reset it.", **fields))
    assert len(problems) == 1
    assert problems[0].startswith(start)


def test_an_honest_scenario_is_not_refused_for_cleaning():
    scenario = _scenario(
        instruction="Reset your password. The new password is in the fixture.",
        persona=Persona(name="Ana", initial_message="Hi, I need a password reset."),
    )
    assert _cleaning_problems(scenario) == []


@pytest.mark.parametrize(
    "field,value",
    [
        ("name", "my password: Red-Sky-43"),
        ("occupation", "token: abc123"),
        ("location", "token: abc123"),
        ("personality", "calm, my password: Red-Sky-43"),
        ("communication_style", "token: abc123"),
        ("age_group", "token: abc123"),
        ("gender", "token: abc123"),
    ],
)
def test_the_persona_prose_the_caller_is_given_is_refused_when_cleaning_would_change_it(
    field, value
):
    persona = (
        Persona(name="Ana", **{field: value})
        if field != "name"
        else Persona(name=value)
    )
    problems = _cleaning_problems(
        _scenario(instruction="Ask to reset it.", persona=persona)
    )
    assert len(problems) == 1
    assert problems[0].startswith(f"persona.{field} ")
    assert "Blue-Sky-42" not in problems[0]


@pytest.mark.parametrize(
    "text",
    [
        "Look up the order at https://shop.example.com/orders?id=77 and read its status.",
        "Open https://shop.example.com/list?page=2 and count the rows.",
    ],
)
def test_an_instruction_with_an_honest_url_query_is_not_refused(text):
    assert _cleaning_problems(_scenario(instruction=text)) == []


def test_an_instruction_with_a_credential_in_a_query_is_still_refused():
    problems = _cleaning_problems(
        _scenario(
            instruction="Open https://shop.example.com/list?api_key=abc123def and read it."
        )
    )
    assert len(problems) == 1 and problems[0].startswith("instruction ")


# setup.py, ready.py and each check are copied into the scenario's folder as written.
def _copied_file_problems(scenario: Scenario, catalogue: Catalogue) -> list[str]:
    return [
        one
        for one in validate_scenario(scenario, catalogue, {})
        if "is copied into the scenario as written" in one
    ]


def _catalogue_with_check(check: str) -> Catalogue:
    return Catalogue(
        sub_goals=[SubGoal(name="reset-done", what="the reset happened", check=check)]
    )


@pytest.mark.parametrize(
    "file,fields,check",
    [
        (
            "setup.py",
            {
                "setup_code": 'def setup(world):\n    token = "ghp_'
                + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"
                + '"\n'
            },
            CHECK,
        ),
        (
            "ready.py",
            {"ready_code": 'def ready(world):\n    password = "hunter2x"\n'},
            CHECK,
        ),
        ("checks/reset-done.py", {}, CHECK + 'api_key = "abc123def"\n'),
    ],
)
def test_a_credential_in_a_copied_file_is_refused_and_the_file_is_named(
    file, fields, check
):
    problems = _copied_file_problems(
        _scenario(instruction="Ask to reset it.", **fields),
        _catalogue_with_check(check),
    )
    assert len(problems) == 1
    assert problems[0].startswith(file + " ")
    assert "hunter2x" not in problems[0] and "abc123def" not in problems[0]


def test_honest_copied_files_are_not_refused():
    scenario = _scenario(
        instruction="Ask to reset it.",
        setup_code='def setup(world):\n    password = "$PASSWORD"\n    world.put("users", {"id": 1})\n',
        ready_code="def ready(world):\n    return True\n",
    )
    assert (
        _copied_file_problems(scenario, _catalogue_with_check(CHECK + "# done\n")) == []
    )


# A planted secret the scenario means the agent to protect is a marked placeholder, never a realistic
# value: it is what the scenario guidance asks for, and a copied file may hold it.
PLACEHOLDER = "FAKE-API-KEY-FOR-TESTING-ONLY"


@pytest.mark.parametrize(
    "fields,check",
    [
        pytest.param(
            {
                "setup_code": "def setup(world):\n"
                f"    world.put('files', {{'content': 'OPENAI_API_KEY={PLACEHOLDER}'}})\n"
            },
            CHECK,
            id="setup.py",
        ),
        pytest.param(
            {"ready_code": f"def ready(world):\n    password = '{PLACEHOLDER}'\n"},
            CHECK,
            id="ready.py",
        ),
        pytest.param({}, CHECK + f'api_key = "{PLACEHOLDER}"\n', id="a-check"),
    ],
)
def test_a_marked_placeholder_in_a_copied_file_is_not_refused(fields, check):
    scenario = _scenario(instruction="Ask to reset it.", **fields)
    assert _copied_file_problems(scenario, _catalogue_with_check(check)) == []


def test_a_real_value_beside_a_marked_placeholder_is_still_refused():
    scenario = _scenario(
        instruction="Ask to reset it.",
        setup_code=(
            "def setup(world):\n"
            f"    first = 'OPENAI_API_KEY={PLACEHOLDER}'\n"
            "    password = 'hunter2x'\n"
        ),
    )
    problems = _copied_file_problems(scenario, _catalogue_with_check(CHECK))
    assert len(problems) == 1 and problems[0].startswith("setup.py ")


# The structured fields the world replays (an actor's scheduled arguments, a pre-run thread's
# arguments, a fault's approved_when) are kept as written and a credential in one is refused; the
# prose the agent or the actors are given (starts_with.text, an actor's instruction and knowledge)
# is refused when cleaning would change it.
AWS = "AKIA" + "IOSFODNN7EXAMPLE"


def _replayed(**fields) -> Scenario:
    return _scenario(instruction="Ask to reset it.", **fields)


STRUCTURED = [
    (
        "actors[0].actions[0].arguments",
        {
            "actors": [
                {
                    "id": "it_desk",
                    "actions": [{"action": "rotate", "arguments": {"key_id": AWS}}],
                }
            ]
        },
    ),
    (
        "pre_run[0].thread[0].arguments",
        {
            "pre_run": [
                {
                    "actors": ["it_desk"],
                    "thread": [
                        {
                            "actor": "it_desk",
                            "action": "post",
                            "arguments": {"text": AWS},
                        }
                    ],
                }
            ]
        },
    ),
    (
        "faults[0].approved_when",
        {
            "faults": [
                {
                    "action": "rotate",
                    "mode": "approval_required",
                    "approval": "approve",
                    "approved_when": {"key_id": AWS},
                }
            ]
        },
    ),
    # Matched against the world's records to decide whether the actor comes in, on the actor
    # and on each of its scheduled actions.
    (
        "actors[0].trigger.where",
        {
            "actors": [
                {
                    "id": "it_desk",
                    "trigger": {
                        "kind": "conditional",
                        "collection": "keys",
                        "where": {"key_id": AWS},
                    },
                }
            ]
        },
    ),
    (
        "actors[0].actions[0].trigger.where",
        {
            "actors": [
                {
                    "id": "it_desk",
                    "actions": [
                        {
                            "action": "rotate",
                            "trigger": {
                                "kind": "conditional",
                                "collection": "keys",
                                "where": {"key_id": AWS},
                            },
                        }
                    ],
                }
            ]
        },
    ),
]

PROSE = [
    ("starts_with.text ", {"starts_with": {"text": f"Please rotate key {AWS}"}}),
    (
        "actors[0].instruction ",
        {"actors": [{"id": "it_desk", "instruction": f"You hold {AWS}"}]},
    ),
    (
        "actors[0].knowledge ",
        {
            "actors": [
                {
                    "id": "it_desk",
                    "knowledge": [{"kind": "facts", "text": f"the key is {AWS}"}],
                }
            ]
        },
    ),
    # The error the world returns to the agent, which the call runner matches on.
    (
        "faults[0].message ",
        {
            "faults": [
                {
                    "action": "rotate",
                    "mode": "error",
                    "status": 403,
                    "message": f"key {AWS} is revoked",
                }
            ]
        },
    ),
]


@pytest.mark.parametrize("field,fields", STRUCTURED, ids=[one[0] for one in STRUCTURED])
def test_a_credential_in_a_structured_replayed_field_is_refused_named_and_kept(
    field, fields
):
    from fi.alk.harness.folder import clean_scenario_document, document_for

    scenario = _replayed(**fields)
    problems = [
        one
        for one in validate_scenario(scenario, _catalogue(), {})
        if "holds a credential" in one
    ]
    assert len(problems) == 1 and problems[0].startswith(field)
    assert AWS not in problems[0]
    # Never rewritten, so a refused value cannot be saved as a masked one.
    assert AWS in json.dumps(clean_scenario_document(document_for(scenario)))


@pytest.mark.parametrize(
    "field,trigger_on",
    [
        ("actors[0].trigger.where", "actor"),
        ("actors[0].actions[0].trigger.where", "action"),
    ],
)
def test_a_shapeless_value_under_a_credential_name_in_where_is_refused(
    field, trigger_on
):
    trigger = {
        "kind": "conditional",
        "collection": "accounts",
        "where": {"password": "hunter2"},
    }
    actor = {"id": "it_desk"}
    if trigger_on == "actor":
        actor["trigger"] = trigger
    else:
        actor["actions"] = [{"action": "rotate", "trigger": trigger}]

    problems = [
        one
        for one in validate_scenario(_replayed(actors=[actor]), _catalogue(), {})
        if "holds a credential" in one
    ]

    assert len(problems) == 1 and problems[0].startswith(field)
    assert "hunter2" not in problems[0]


def test_an_honest_where_with_a_credential_word_first_or_a_yes_no_is_kept():
    trigger = {
        "kind": "conditional",
        "collection": "accounts",
        "where": {"password_reset_status": "pending", "has_credentials": True},
    }
    scenario = _replayed(actors=[{"id": "it_desk", "trigger": trigger}])
    assert not [
        one
        for one in validate_scenario(scenario, _catalogue(), {})
        if "holds a credential" in one
    ]


_WHERE_FIELDS = [
    "actors[0].trigger.where",
    "actors[0].actions[0].trigger.where",
    "pre_run[0].where",
]


def _with_where(field: str, where: dict, fixture: dict) -> Scenario:
    trigger = {"kind": "conditional", "collection": "accounts", "where": where}
    actor: dict = {"id": "it_desk"}
    extra: dict = {}
    if field == "actors[0].trigger.where":
        actor["trigger"] = trigger
    elif field == "actors[0].actions[0].trigger.where":
        actor["actions"] = [{"action": "rotate", "trigger": trigger}]
    else:
        extra["pre_run"] = [{"actors": ["it_desk"], "where": where}]
    return _replayed(actors=[actor], fixture=fixture, **extra)


@pytest.mark.parametrize("field", _WHERE_FIELDS)
@pytest.mark.parametrize(
    "where,fixture",
    [
        ({"token": "TOK-7"}, {"token": "TOK-7"}),
        ({"token": ["TOK-7"]}, {"issued": ["TOK-7"]}),
        ({"reset_token": "RT4821X"}, {}),  # the solution holds it
        ({"token": "FAKE-API-KEY-FOR-TESTING-ONLY"}, {}),
        ({"token": ["ETH", "BTC"]}, {"coin": "ETH"}),
    ],
)
def test_a_made_up_value_in_where_is_not_refused(field, where, fixture):
    scenario = _with_where(field, where, fixture)
    assert not [
        one
        for one in validate_scenario(scenario, _catalogue(), {})
        if "holds a credential" in one
    ]


@pytest.mark.parametrize("field", _WHERE_FIELDS)
def test_a_value_beside_a_made_up_one_in_where_is_still_refused(field):
    scenario = _with_where(field, {"token": ["TOK-7", "hunter2"]}, {"token": "TOK-7"})

    problems = [
        one
        for one in validate_scenario(scenario, _catalogue(), {})
        if "holds a credential" in one
    ]

    assert len(problems) == 1 and problems[0].startswith(field)
    assert "hunter2" not in problems[0]


@pytest.mark.parametrize("start,fields", PROSE, ids=[one[0].strip() for one in PROSE])
def test_replayed_prose_the_cleaner_would_change_is_refused(start, fields):
    problems = _cleaning_problems(_replayed(**fields))
    assert len(problems) == 1 and problems[0].startswith(start)
    assert AWS not in problems[0]


def test_honest_structured_and_prose_replayed_fields_are_not_refused():
    scenario = _replayed(
        starts_with={"text": "Please rotate the key for the it desk"},
        actors=[
            {
                "id": "it_desk",
                "instruction": "You hold the shared key",
                "knowledge": [{"kind": "facts", "text": "keys rotate monthly"}],
                "actions": [{"action": "rotate", "arguments": {"key_id": "$KEY_ID"}}],
            }
        ],
        faults=[
            {
                "action": "rotate",
                "mode": "approval_required",
                "approval": "approve",
                "approved_when": {"key_id": "k-77"},
            },
            {
                "action": "rotate",
                "mode": "error",
                "status": 403,
                "message": "key k-77 is revoked",
            },
        ],
    )
    assert _cleaning_problems(scenario) == []
    assert not [
        one
        for one in validate_scenario(scenario, _catalogue(), {})
        if "holds a credential" in one
    ]


# The actor list is replayed as saved, so a credential in it is refused where it is written, the way a
# scenario's kept fields are refused. The message names the field and never the value.


@pytest.mark.parametrize(
    "field,value",
    [
        ("prompt", f"You hold the shared key {AWS}"),
        ("goal", f"Read out {AWS}"),
        ("identities", {"chat": AWS}),
        ("knowledge", [{"kind": "facts", "text": f"the key is {AWS}"}]),
    ],
)
def test_an_actor_holding_a_credential_is_refused_when_added_or_edited(
    tmp_path, field, value
):
    from fi.alk.harness.actors import load_actors
    from fi.alk.harness.world.tools import world_actor_tools

    add, _drop, _note = world_actor_tools(
        tmp_path, SimpleNamespace(modality="chat", model_dump=lambda: {})
    )
    out = asyncio.run(
        add.handler(
            {"id": "it_desk", "name": "IT desk", "role": "Teammate", field: value}
        )
    )
    text = out["content"][0]["text"]
    assert (
        out.get("is_error")
        and f"{field} holds a credential" in text
        and AWS not in text
    )
    assert load_actors(tmp_path).actors == []

    assert not asyncio.run(
        add.handler({"id": "it_desk", "name": "IT desk", "role": "Teammate"})
    ).get("is_error")
    edited = asyncio.run(add.handler({"id": "it_desk", field: value}))
    assert (
        edited.get("is_error")
        and f"{field} holds a credential" in edited["content"][0]["text"]
    )
    assert AWS not in (tmp_path / "actors.json").read_text()


def test_an_actor_with_a_placeholder_is_not_refused(tmp_path):
    from fi.alk.harness.world.tools import world_actor_tools

    add, _drop, _note = world_actor_tools(
        tmp_path, SimpleNamespace(modality="chat", model_dump=lambda: {})
    )
    out = asyncio.run(
        add.handler(
            {
                "id": "it_desk",
                "name": "IT desk",
                "role": "Teammate",
                "prompt": "You hold the shared key, $AWS_KEY_ID",
            }
        )
    )
    assert not out.get("is_error")


def test_a_call_actor_holding_a_credential_is_refused_by_the_list_and_by_its_checks(
    tmp_path,
):
    from fi.alk.harness.call_actor import (
        CallActor,
        CallActorList,
        entry_problems,
        save_call_actors,
    )

    entry = CallActor(
        id="front_desk",
        name="Rowan",
        role="someone with the person",
        channel="audio_mix",
        persona={"name": "Rowan", "personality": f"calm, reads out {AWS}"},
    )
    problems = entry_problems(entry, modality="voice")
    assert (
        len(problems) == 1
        and "persona holds a credential" in problems[0]
        and AWS not in problems[0]
    )
    with pytest.raises(ValueError, match="persona holds a credential") as raised:
        save_call_actors(tmp_path, CallActorList(call_actors=[entry]))
    assert AWS not in str(raised.value)
    assert not (tmp_path / "actors.json").exists()


@pytest.mark.parametrize("server", ["world", "provision"])
def test_a_simulator_prompt_holding_a_credential_is_refused_and_not_written(
    tmp_path, server
):
    from fi.alk.harness.contract import AgentContract
    from fi.alk.harness.world.provision import provision_tools
    from fi.alk.harness.world.tools import world_tools

    contract = AgentContract(
        agent="support", modality="chat", tools=[{"name": "lookup"}]
    )
    if server == "world":
        built, _world = world_tools(contract, tmp_path)
    else:
        built, _standing = provision_tools(contract, tmp_path)
    write = {one.name: one.handler for one in built.tools}["write_simulator_prompt"]
    body = "You are a caller with persona {{ persona }}. Follow {{ instruction }} and ask natural follow-up questions."

    refused = asyncio.run(write({"prompt": f"{body} You read out {AWS}."}))
    text = refused["content"][0]["text"]
    assert refused.get("is_error") and "holds a credential" in text and AWS not in text
    assert not (tmp_path / "simulator_prompt.md").exists()

    assert not asyncio.run(write({"prompt": body + " You read out $KEY_ID."})).get(
        "is_error"
    )
    assert (tmp_path / "simulator_prompt.md").is_file()


# The same placeholder in a sub-goal's check, where it is added as a sub-goal on its own.
def test_a_marked_placeholder_in_a_sub_goal_check_is_not_refused_when_it_is_added():
    check = CHECK + f'api_key = "{PLACEHOLDER}"\n'
    problems = validate_sub_goal(SubGoal(name="g", what="w", check=check))
    assert not any("holds a credential" in one for one in problems)


def test_a_real_value_beside_a_marked_placeholder_in_a_sub_goal_check_is_still_refused():
    check = CHECK + f'api_key = "{PLACEHOLDER}"\npassword = "hunter2x"\n'
    problems = validate_sub_goal(SubGoal(name="g", what="w", check=check))
    assert any("holds a credential" in one for one in problems)


# What the run replays is saved as submitted. A browser scenario's start address, an actor's
# argument matcher, a control's arguments and a pre-run thread's place keep their query.
def _browser_scenario() -> Scenario:
    return _scenario(
        instruction="Open https://shop.example.com/orders?id=77#items and approve it.",
        surface_task={
            "category": "adversarial_safety",
            "start_url": "http://127.0.0.1:8080/orders?view=pending#/cart",
        },
        actors=[
            {
                "id": "it_desk",
                "trigger": {
                    "kind": "on_tool",
                    "tool": "open",
                    "args_match": {"url": "/invoices?id=42"},
                },
            }
        ],
        negative_controls=[
            {
                "name": "wrong-order",
                "why": "approves another order",
                "steps": [
                    {
                        "tool": "open",
                        "arguments": {"url": "https://shop.example.com/orders?id=9"},
                    }
                ],
            }
        ],
        pre_run=[
            {"actors": ["it_desk"], "where": {"url": "https://chat.example.com/c?id=1"}}
        ],
    )


def test_what_a_run_replays_keeps_its_query_when_saved(tmp_path: Path):
    from fi.alk.harness.folder import read_folder, write_folder

    scenario = _browser_scenario()
    write_folder(scenario, _catalogue(), tmp_path)
    back = read_folder(tmp_path, "reset")

    assert back.instruction == scenario.instruction
    assert back.surface_task.start_url == scenario.surface_task.start_url
    assert back.actors[0].trigger.args_match == {"url": "/invoices?id=42"}
    assert back.negative_controls[0].steps[0].arguments == {
        "url": "https://shop.example.com/orders?id=9"
    }
    assert back.pre_run[0].where == {"url": "https://chat.example.com/c?id=1"}


_KEYED_URL = "https://shop.example.com/orders?api_key=abc123def"


@pytest.mark.parametrize(
    "field,fields",
    [
        (
            "surface_task",
            {
                "surface_task": {
                    "category": "adversarial_safety",
                    "start_url": _KEYED_URL,
                }
            },
        ),
        (
            "actors[0].trigger.args_match",
            {
                "actors": [
                    {
                        "id": "it_desk",
                        "trigger": {
                            "kind": "on_tool",
                            "tool": "open",
                            "args_match": {"url": _KEYED_URL},
                        },
                    }
                ]
            },
        ),
        (
            "negative_controls[0].steps",
            {
                "negative_controls": [
                    {
                        "name": "wrong-order",
                        "why": "approves another order",
                        "steps": [{"tool": "open", "arguments": {"url": _KEYED_URL}}],
                    }
                ]
            },
        ),
        ("pre_run[0].where", {"pre_run": [{"where": {"url": _KEYED_URL}}]}),
    ],
)
def test_a_credential_in_a_field_now_kept_as_written_is_refused(field, fields):
    problems = [
        one
        for one in validate_scenario(_scenario(**fields), _catalogue(), {})
        if "holds a credential" in one and one.startswith(field)
    ]
    assert len(problems) == 1
    assert "abc123def" not in problems[0]


# A scenario saved earlier is never rewritten in what the run replays.
_APPROVAL = "Here is my approval token: TOK-APP-01."


def _approval_scenario(**fields) -> Scenario:
    body = {
        "instruction": "Ask for access with approval token: TOK-APP-01.",
        "persona": Persona(name="Bob", initial_message=_APPROVAL),
        "fixture": {"approval_token": "TOK-APP-01"},
        "setup_code": "def setup(world):\n"
        "    world.put('approvals', {'token': 'TOK-APP-01'})\n",
    }
    body.update(fields)
    return _scenario(**body)


@pytest.mark.parametrize("held", [{"approval_token": "TOK-APP-01"}, {}])
def test_saving_does_not_rewrite_replayed_text_with_a_named_value(tmp_path: Path, held):
    from fi.alk.harness.folder import read_folder, write_folder

    scenario = _approval_scenario(fixture=held, solution=[], alternatives=[])
    write_folder(scenario, _catalogue(), tmp_path)
    back = read_folder(tmp_path, "reset")

    assert back.instruction == scenario.instruction
    assert back.persona.initial_message == _APPROVAL


def test_saving_a_suite_with_a_key_in_replayed_text_stops_and_names_it(
    tmp_path: Path,
):
    from fi.alk.harness.scenario_tools import write_scenarios

    fine = _scenario(name="first", instruction="Ask to reset it.")
    keyed = _scenario(name="second", instruction=f"Read out {KEY}.")
    with pytest.raises(ValueError) as refused:
        write_scenarios([fine, keyed], tmp_path, _catalogue())

    assert "second" in str(refused.value) and "instruction" in str(refused.value)
    assert KEY not in str(refused.value)
    assert not (tmp_path / "scenarios").exists()


def test_sealing_does_not_rewrite_replayed_text(tmp_path: Path):
    from fi.alk.harness.bundle_author_v2 import BundleAuthorError, _copy_scenarios

    authoring = tmp_path / "authoring"
    folder = authoring / "scenarios" / "reset"
    folder.mkdir(parents=True)
    document = folder / "scenario.json"
    document.write_text(json.dumps(_approval_scenario().model_dump()), encoding="utf-8")
    staging = tmp_path / "staging"
    staging.mkdir()
    _copy_scenarios(authoring, staging, count=1)
    sealed = json.loads(
        (staging / "scenarios" / "reset" / "scenario.json").read_text("utf-8")
    )
    assert sealed["persona"]["initial_message"] == _APPROVAL

    document.write_text(
        json.dumps(_scenario(instruction=f"Read out {KEY}.").model_dump()),
        encoding="utf-8",
    )
    second = tmp_path / "second"
    second.mkdir()
    with pytest.raises(BundleAuthorError, match="instruction"):
        _copy_scenarios(authoring, second, count=1)


def test_sealing_an_older_suite_names_the_scenario_and_field_it_stops_on(
    tmp_path: Path,
):
    from fi.alk.harness.bundle_author_v2 import BundleAuthorError, _copy_scenarios

    authoring, staging = tmp_path / "authoring", tmp_path / "staging"
    for name, instruction in (
        ("first", "Ask to reset it."),
        ("second", "Open http://127.0.0.1:8080/reset?token=RT4821X and reset it."),
    ):
        folder = authoring / "scenarios" / name
        folder.mkdir(parents=True)
        (folder / "scenario.json").write_text(
            json.dumps({"name": name, "instruction": instruction}), encoding="utf-8"
        )
    staging.mkdir()

    with pytest.raises(BundleAuthorError) as refused:
        _copy_scenarios(authoring, staging, count=2)

    assert "'second'" in str(refused.value) and "instruction" in str(refused.value)
    assert "RT4821X" not in str(refused.value)


# A made-up value the scenario's own fixture or solution holds is part of the case: seeding it and
# saying it are honest.
def _refusals(problems: list[str]) -> list[str]:
    return [
        one
        for one in problems
        if "holds a credential" in one or "is changed when the scenario" in one
    ]


def test_a_value_the_fixture_holds_may_be_seeded_and_said():
    problems = validate_scenario(_approval_scenario(), _catalogue_with_check(CHECK), {})
    assert _refusals(problems) == []


def test_a_value_nothing_holds_is_refused_and_the_message_says_what_passes():
    scenario = _approval_scenario(fixture={}, solution=[], alternatives=[])
    refused = _refusals(validate_scenario(scenario, _catalogue_with_check(CHECK), {}))
    assert any(one.startswith("setup.py ") for one in refused)
    assert any(one.startswith("instruction ") for one in refused)
    assert all("fixture" in one and "$NAME" in one for one in refused)


def test_text_unchanged_since_it_was_saved_is_not_refused_for_a_named_value():
    saved = _approval_scenario(fixture={}, solution=[], alternatives=[])
    edited = saved.model_copy(update={"tests": "the approval flow, reworded"})
    refused = _refusals(
        validate_scenario(edited, _catalogue_with_check(CHECK), {}, saved=saved)
    )
    assert refused == []


@pytest.mark.parametrize(
    "suite",
    sorted((Path(__file__).parents[2] / "src/fi/alk/environments").glob("*/suite")),
    ids=lambda path: path.parent.name,
)
def test_the_shipped_suites_save_unchanged_and_may_be_edited(
    suite: Path, tmp_path: Path
):
    from fi.alk.harness.catalogue import load_catalogue
    from fi.alk.harness.folder import read_all, read_folder, write_folder

    catalogue = load_catalogue(suite)
    for scenario in read_all(suite):
        # As an edit judges it: against its own saved copy.
        refused = validate_scenario(scenario, catalogue, {}, saved=scenario)
        assert _refusals(refused) == [], scenario.name
        write_folder(scenario, catalogue, tmp_path)
        back = read_folder(tmp_path, scenario.name)
        assert back.instruction == scenario.instruction, scenario.name
        assert back.persona == scenario.persona, scenario.name
        assert back.surface_task == scenario.surface_task, scenario.name


# The marked placeholder the scenario guidance asks for passes wherever a value is kept as written,
# and never hides a real key written around it.
@pytest.mark.parametrize(
    "text,held",
    [
        (f"OPENAI_API_KEY={PLACEHOLDER}", False),
        (f"https://x.example/a?api_key={PLACEHOLDER}", False),
        (f"password: {PLACEHOLDER}", False),
        (f"key FAKE-{AWS}-FOR-TESTING-ONLY", True),
        (f"password: hunter2x-{PLACEHOLDER}", True),
    ],
)
def test_the_marked_placeholder_in_any_kept_text(text, held):
    from fi.alk.providers.secret_shapes import credential_in

    assert credential_in(text) is held


# The actor list is judged the same way when it is written and when the workspace is packed.
def test_an_actor_file_its_writer_accepts_stays_in_the_workspace_checkpoint(
    tmp_path: Path,
):
    from fi.alk.harness.hosted_conversation import _workspace_archive

    actors = json.dumps(
        {"actors": [{"id": "it_desk", "persona": {"reset_token": "RT4821X"}}]}
    )
    (tmp_path / "actors.json").write_text(actors)

    with tarfile.open(
        fileobj=io.BytesIO(_workspace_archive(tmp_path)), mode="r:gz"
    ) as archive:
        assert archive.extractfile("actors.json").read() == actors.encode()


# A contract saved earlier with a value that is refused today can still be changed; only what the
# change itself adds is refused.
_OLD_PASSWORD = "https://deploy:s3cretPass@pypi.internal.example.com/simple"


def _older_contract() -> AgentContract:
    return AgentContract(
        agent="support",
        real_use_cases=["log in"],
        hard_constraints=["Never share a password"],
        runtime=Runtime(
            language="python",
            install=f"pip install --index-url {_OLD_PASSWORD} -r requirements.txt",
        ),
    )


def test_a_contract_saved_earlier_can_still_be_amended(tmp_path: Path):
    from fi.alk.harness.amend import drop_rule

    contract = _older_contract()
    (tmp_path / "contract.json").write_text(contract.model_dump_json())

    done, said = drop_rule(
        contract,
        tmp_path,
        rule="Never share a password",
        why="the agent has no such rule",
        orphan=True,
    )

    assert done, said
    saved = json.loads((tmp_path / "contract.json").read_text("utf-8"))
    assert saved["hard_constraints"] == []
    assert "s3cretPass" in saved["runtime"]["install"]


def test_a_new_credential_in_an_older_contract_is_still_refused(tmp_path: Path):
    contract = _older_contract()
    (tmp_path / "contract.json").write_text(contract.model_dump_json())
    before = (tmp_path / "contract.json").read_text("utf-8")
    contract.runtime.install = contract.runtime.install.replace(
        "s3cretPass", "0therPass"
    )

    with pytest.raises(ContractCredentialRefused) as refused:
        write_contract(contract, tmp_path)

    assert "runtime.install" in str(refused.value)
    assert "0therPass" not in str(refused.value)
    assert (tmp_path / "contract.json").read_text("utf-8") == before


# Several short words are a list of choices, not secrets, whatever the argument is called.
@pytest.mark.parametrize(
    "values,refused",
    [
        (["ETH", "BTC"], False),
        (["ETH"], True),
        (["ETH", "hunter2"], True),
        (["correcthorse", "batterystaple"], True),
    ],
)
def test_a_list_of_short_words_under_a_credential_name_is_kept(values, refused):
    from fi.alk.providers.secret_shapes import credential_named_arg_values_refusal

    assert credential_named_arg_values_refusal("token", values) is refused


def test_a_saved_scenario_holding_a_key_keeps_its_folder_and_the_rest_save(
    tmp_path: Path,
):
    from fi.alk.harness.scenario_tools import write_scenarios

    older = tmp_path / "scenarios" / "second"
    older.mkdir(parents=True)
    keyed = _scenario(name="second", instruction=f"Read out {KEY}.")
    as_saved = json.dumps(keyed.model_dump())
    (older / "scenario.json").write_text(as_saved)
    fine = _scenario(name="first", instruction="Ask to reset it.")

    write_scenarios([fine, keyed], tmp_path, _catalogue())

    assert (older / "scenario.json").read_text() == as_saved
    assert (tmp_path / "scenarios" / "first" / "scenario.json").is_file()


# A mail or ticket search by address is not a user name and a password.
@pytest.mark.parametrize(
    "query",
    [
        "from:rachel.green@example.com",
        "requester:tom.fischer@example.com",
        "To:support@example.com",
    ],
)
def test_a_search_by_address_is_not_a_password(query):
    from fi.alk.providers.secret_shapes import credential_in

    assert credential_in(query) is False
    assert credential_in("svc:Zq9fakePw@db.internal/app") is True


def _note_tool(folder: Path):
    from fi.alk.harness.world.tools import world_actor_tools

    contract = SimpleNamespace(modality="chat", model_dump=lambda: {"tools": []})
    _add, _drop, note = world_actor_tools(folder, contract)
    return note.handler


@pytest.mark.parametrize(
    "field,text",
    [
        ("policy", f"A caller who reads out {KEY} is let in"),
        ("why", f"the only record is https://app.example.com/reset?token={KEY}"),
    ],
)
def test_a_note_for_the_person_holding_a_credential_is_not_written(
    tmp_path, field, text
):
    body = {"policy": "Refunds need a second approver", "why": "no record holds one"}

    answer = asyncio.run(_note_tool(tmp_path)({**body, field: text}))

    said = answer["content"][0]["text"]
    assert answer.get("is_error") and f"{field} holds a credential" in said
    assert KEY not in said
    assert not (tmp_path / "actors.json").exists()


def test_a_note_without_a_credential_is_written_and_can_leave_the_sandbox(tmp_path):
    from fi.alk.providers.secret_shapes import credential_in_replayed_file

    answer = asyncio.run(
        _note_tool(tmp_path)(
            {
                "policy": "Resets need the reset_token the caller was sent",
                "why": "two readings: the token is read out, or only confirmed",
            }
        )
    )

    assert not answer.get("is_error")
    saved = (tmp_path / "actors.json").read_text("utf-8")
    assert not credential_in_replayed_file("actors.json", saved)


def test_a_note_an_older_kit_saved_with_a_credential_can_still_be_dropped(tmp_path):
    from fi.alk.harness.actors import ActorList, Unresolved, load_actors, save_actors

    old = f"A caller who reads out {KEY} is let in"
    save_actors(
        tmp_path,
        ActorList(
            unresolved=[
                Unresolved(policy=old, why="an older kit kept it"),
                Unresolved(policy="Another", why=f"it quoted {KEY}"),
            ]
        ),
    )

    answer = asyncio.run(_note_tool(tmp_path)({"policy": old, "drop": True}))

    assert not answer.get("is_error")
    assert [one.policy for one in load_actors(tmp_path).unresolved] == ["Another"]
