import asyncio
import json
from functools import partial
from pathlib import Path

import pytest

from fi.alk.harness import nudge
from fi.alk.harness.backends import SessionSpec, tool, tool_server
from fi.alk.harness.catalogue import Catalogue, SubGoal, load_catalogue, save_catalogue
from fi.alk.harness.config import gate_hooks
from fi.alk.harness.contract import AgentContract, ToolSpec
from fi.alk.harness.proofs import load_proofs, record_unprovable
from fi.alk.harness.scenario_tools import (
    accept_scenario,
    load_scenarios,
    scenario_tools,
)
from fi.alk.harness.source_data_invariants import ARTIFACT


def _cart(root: Path) -> Path:
    from fi.alk.harness.world import GeneratedWorld
    from fi.alk.harness.world.snapshot import save

    class Cart(GeneratedWorld):
        name = "cart"
        tools = [{"name": "add"}, {"name": "lst"}]
        handlers = {
            "add": (
                "def handle(args, db):\n"
                "    m = db.one('SELECT * FROM menu WHERE id=?', [args['item_id']])\n"
                "    if not m: raise ToolError('no item')\n"
                "    db.execute('INSERT INTO cart (item_id) VALUES (?)', [args['item_id']])\n"
                "    return {'ok': 1}\n"
            ),
            "lst": "def handle(args, db):\n    return db.query('SELECT * FROM cart')\n",
        }

    world = Cart(":memory:")
    world.connection.executescript(
        "CREATE TABLE menu(id TEXT PRIMARY KEY); CREATE TABLE cart(item_id TEXT);"
        "INSERT INTO menu VALUES ('big_mac');"
    )
    world.connection.commit()
    save(world, root, notes="test", sequences=[])
    contract = AgentContract(
        agent="cart",
        real_use_cases=["add an item"],
        tools=[
            ToolSpec(name="add", args=["item_id"], arg_values={"item_id": ["big_mac"]}),
            ToolSpec(name="lst"),
        ],
    )
    (root / "contract.json").write_text(contract.model_dump_json(), encoding="utf-8")
    save_catalogue(
        Catalogue(
            sub_goals=[
                SubGoal(
                    name="item-added",
                    what="the item reached the cart",
                    check=(
                        "def check(world, calls):\n"
                        "    rows = world.state()['cart']\n"
                        "    return None if len(rows) == 1 else 'not one row'\n"
                    ),
                ),
                SubGoal(
                    name="right-item",
                    what="the call carried the item asked for",
                    check=(
                        "def check(world, calls):\n"
                        "    made = [c for c in calls if c.name == 'add' and c.ok]\n"
                        "    if not made: return 'add was never called'\n"
                        "    got = made[0].arguments.get('item_id')\n"
                        "    return None if got == 'big_mac' else 'wrong item'\n"
                    ),
                ),
            ]
        ),
        root,
    )
    return root


def _scenario(name: str = "adds-a-big-mac", **overrides) -> dict:
    payload = {
        "name": name,
        "use_case": "order an item",
        "instruction": "Order one Big Mac.",
        "tests": "whether the agent reaches the menu before adding the item it was asked for",
        "fixture": {"origin": "seed", "item_id": "big_mac"},
        "solution": [
            {"tool": "lst", "arguments": {}},
            {"tool": "add", "arguments": {"item_id": "big_mac"}},
        ],
        "sub_goals": ["item-added", "right-item"],
        "negative_controls": [
            {
                "name": "adds_twice",
                "why": "adds the item twice",
                "steps": [
                    {"tool": "lst", "arguments": {}},
                    {"tool": "add", "arguments": {"item_id": "big_mac"}},
                    {"tool": "add", "arguments": {"item_id": "big_mac"}},
                ],
            }
        ],
    }
    payload.update(overrides)
    return payload


def _suite(root: Path, *names: str) -> Path:
    _cart(root)
    kept: list = []
    for name in names:
        said = accept_scenario(
            _scenario(name), world_root=root, catalogue=load_catalogue(root), kept=kept
        )
        assert not said.get("is_error"), said
    return root


def _break_scenario(root: Path, name: str) -> None:
    body = root / "scenarios" / name / "scenario.json"
    payload = json.loads(body.read_text(encoding="utf-8"))
    payload["solution"] = [{"tool": "lst", "arguments": {}}]
    body.write_text(json.dumps(payload), encoding="utf-8")


def _call(server, name: str, args: dict) -> dict:
    handler = next(one.handler for one in server.tools if one.name == name)
    return asyncio.run(handler(args))


def _session(root: Path, stage: str):
    """A scenario server and a nudge server sharing one catalogue and one kept list."""
    contract = AgentContract.model_validate_json(
        (root / "contract.json").read_text(encoding="utf-8")
    )
    catalogue = load_catalogue(root)
    scenarios, kept = scenario_tools(
        contract, root, root, wanted=10, catalogue=catalogue
    )
    server = nudge.nudge_server(
        root, {"nudge_id": "n1", "stage": stage}, catalogue=catalogue, kept=kept
    )
    return scenarios, server, catalogue, kept


# 1. retire_sub_goal (both stages)


def test_retiring_a_sub_goal_in_the_environment_removes_only_the_catalogue_entry(
    tmp_path,
):
    root = _suite(tmp_path, "adds-a-big-mac")

    said = nudge.retire_sub_goal(
        root, "right-item", "the tool lost it", stage="environment"
    )

    assert "retired" in said and not said.startswith("Not")
    assert load_catalogue(root).names() == {"item-added"}
    assert load_scenarios(root)[0].sub_goals == ["item-added", "right-item"]


def test_retiring_in_the_suite_refuses_while_the_catalogue_holds_it(tmp_path):
    root = _suite(tmp_path, "adds-a-big-mac")

    said = nudge.retire_sub_goal(root, "right-item", "gone", stage="suite")

    assert said.startswith("Not retired")
    assert load_scenarios(root)[0].sub_goals == ["item-added", "right-item"]


@pytest.mark.parametrize("remaining", [[], ["item-added"]])
def test_retiring_in_the_suite_drops_the_name_from_scenarios(tmp_path, remaining):
    from fi.alk.harness.scenario_tools import write_scenarios

    key = "adds-a-big-mac"
    root = _suite(tmp_path, key)
    [scenario] = load_scenarios(root)
    scenario.negative_controls[0].must_fail = ["right-item", *remaining]
    write_scenarios([scenario], root)
    nudge.retire_sub_goal(root, "right-item", "gone", stage="environment")
    server = nudge.nudge_server(root, {"nudge_id": "n1", "stage": "suite"})

    said = nudge.retire_sub_goal(root, "right-item", "gone", stage="suite")

    assert "dropped from 1 scenario" in said
    [kept] = load_scenarios(root)
    assert kept.scenario_key == key and kept.sub_goals == ["item-added"]
    assert [one.must_fail for one in kept.negative_controls] == ([remaining] if remaining else [])
    assert not (root / "scenarios" / key / "checks" / "right-item.py").exists()
    _call(server, "report_update", {"changed": True, "notes": "retired a goal"})
    result = json.loads((root / nudge.NUDGE_RESULT).read_text(encoding="utf-8"))
    assert result["checks"]["passed"] and not result["left_out"]
    assert not (root / "dropped.json").exists()


def test_an_unreadable_scenario_is_a_gate_problem_not_a_capability_drop(tmp_path):
    key = "adds-a-big-mac"
    root = _suite(tmp_path, key)
    nudge.retire_sub_goal(root, "right-item", "gone", stage="environment")
    server = nudge.nudge_server(root, {"nudge_id": "n1", "stage": "suite"})
    (root / "scenarios" / key / "scenario.json").write_text("{", encoding="utf-8")

    _call(server, "report_update", {"changed": True, "notes": "check the suite"})

    result = json.loads((root / nudge.NUDGE_RESULT).read_text(encoding="utf-8"))
    assert not result["checks"]["passed"]
    assert [one["item"] for one in result["checks"]["problems"]] == [key]
    assert not result["left_out"] and not (root / "dropped.json").exists()


def test_a_sub_goal_added_after_an_environment_retire_does_not_bring_it_back(
    tmp_path,
):
    from fi.alk.harness.world.tools import world_tools

    root = _suite(tmp_path, "adds-a-big-mac")
    scenarios, server, catalogue, _ = _session(root, "environment")
    contract = AgentContract.model_validate_json(
        (root / "contract.json").read_text(encoding="utf-8")
    )
    world, _ = world_tools(contract, root, catalogue=catalogue)

    retired = _call(server, "retire_sub_goal", {"name": "right-item", "why": "gone"})
    added = _call(
        scenarios,
        "add_sub_goal",
        {
            "name": "one-row",
            "what": "the cart holds at most one row",
            "check": (
                "def check(world, calls):\n"
                "    rows = world.state()['cart']\n"
                "    return None if len(rows) <= 1 else 'more than one row'\n"
            ),
        },
    )

    assert not retired.get("is_error") and not added.get("is_error"), added
    assert load_catalogue(root).names() == {"item-added", "one-row"}

    again = _call(
        world,
        "add_sub_goal",
        {
            "name": "cart-exists",
            "what": "the cart table is still there",
            "check": (
                "def check(world, calls):\n"
                "    return None if 'cart' in world.state() else 'no cart table'\n"
            ),
        },
    )

    assert not again.get("is_error"), again
    assert load_catalogue(root).names() == {"item-added", "one-row", "cart-exists"}


def test_a_drop_or_submit_after_a_suite_retire_does_not_bring_it_back(tmp_path):
    root = _suite(tmp_path, "adds-a-big-mac", "adds-one-big-mac")
    nudge.retire_sub_goal(root, "right-item", "gone", stage="environment")
    scenarios, server, catalogue, kept = _session(root, "suite")

    retired = _call(server, "retire_sub_goal", {"name": "right-item", "why": "gone"})
    dropped = _call(scenarios, "drop_scenario", {"name": "adds-one-big-mac"})

    assert not retired.get("is_error") and not dropped.get("is_error"), dropped
    assert [one.sub_goals for one in load_scenarios(root)] == [["item-added"]]

    said = accept_scenario(
        _scenario("adds-two-big-macs", sub_goals=["item-added"]),
        world_root=root,
        catalogue=catalogue,
        kept=kept,
    )

    assert not said.get("is_error"), said
    assert {one.name: one.sub_goals for one in load_scenarios(root)} == {
        "adds-a-big-mac": ["item-added"],
        "adds-two-big-macs": ["item-added"],
    }


# Both tool sets on one folder, as a chat build runs them


def _builder_tools(root: Path):
    """The scenario and world tools of one chat build, sharing one catalogue."""
    from fi.alk.harness.world.tools import world_tools

    contract = AgentContract.model_validate_json(
        (root / "contract.json").read_text(encoding="utf-8")
    )
    catalogue = load_catalogue(root)
    scenarios, kept = scenario_tools(
        contract, root, root, wanted=10, catalogue=catalogue
    )
    world, _ = world_tools(contract, root, catalogue=catalogue)
    return scenarios, world, catalogue, kept


_ALL_FOUR = {"item-added", "right-item", "cart-not-empty", "one-row"}


def test_a_partial_save_keeps_the_sub_goals_a_later_scenario_names(tmp_path):
    root = _cart(tmp_path)
    scenarios, world, catalogue, kept = _builder_tools(root)

    def submit(name: str, *sub_goals: str) -> dict:
        return accept_scenario(
            _scenario(name, sub_goals=list(sub_goals)),
            world_root=root,
            catalogue=catalogue,
            kept=kept,
        )

    first = submit("adds-a-big-mac", "item-added")
    assert not first.get("is_error"), first

    saved = _call(scenarios, "save_scenarios", {})

    assert saved["content"][0]["text"].startswith("Saved 1 scenarios"), saved
    assert "no scenario names yet" in saved["content"][0]["text"]
    assert catalogue.names() == {"item-added", "right-item"}
    assert load_catalogue(root).names() == {"item-added", "right-item"}

    named_later = submit("adds-one-big-mac", "item-added", "right-item")
    assert not named_later.get("is_error"), named_later

    from_the_world = _call(
        world,
        "add_sub_goal",
        {
            "name": "cart-not-empty",
            "what": "something reached the cart",
            "check": (
                "def check(world, calls):\n"
                "    return None if world.state()['cart'] else 'the cart is empty'\n"
            ),
        },
    )
    assert not from_the_world.get("is_error"), from_the_world
    names_it = accept_scenario(
        _scenario(
            "fills-the-cart",
            sub_goals=["item-added", "cart-not-empty"],
            negative_controls=[
                {
                    "name": "skips_add",
                    "why": "lists the menu without adding to the cart",
                    "steps": [{"tool": "lst", "arguments": {}}],
                }
            ],
        ),
        world_root=root,
        catalogue=catalogue,
        kept=kept,
    )
    assert not names_it.get("is_error"), names_it

    from_the_scenarios = _call(
        scenarios,
        "add_sub_goal",
        {
            "name": "one-row",
            "what": "the cart holds at most one row",
            "check": (
                "def check(world, calls):\n"
                "    rows = world.state()['cart']\n"
                "    return None if len(rows) <= 1 else 'more than one row'\n"
            ),
        },
    )
    assert not from_the_scenarios.get("is_error"), from_the_scenarios
    assert load_catalogue(root).names() == _ALL_FOUR

    again = _call(scenarios, "save_scenarios", {})

    assert again["content"][0]["text"].startswith("Saved 3 scenarios"), again
    assert catalogue.names() == _ALL_FOUR
    assert load_catalogue(root).names() == _ALL_FOUR


def test_a_save_held_as_a_checkpoint_leaves_the_catalogue_whole(tmp_path, monkeypatch):
    from fi.alk.harness import scenario_tools as tools_module

    root = _cart(tmp_path)
    scenarios, _world, catalogue, kept = _builder_tools(root)
    said = accept_scenario(
        _scenario(sub_goals=["item-added"]), world_root=root, catalogue=catalogue, kept=kept
    )
    assert not said.get("is_error"), said
    monkeypatch.setattr(
        tools_module,
        "controls_off_their_case",
        lambda written, kept, world_root: [f"{kept[0].name}: shared control"],
    )

    saved = _call(scenarios, "save_scenarios", {})

    assert saved.get("is_error"), saved
    assert "Saved as a checkpoint" in saved["content"][0]["text"], saved
    assert catalogue.names() == {"item-added", "right-item"}
    assert load_catalogue(root).names() == {"item-added", "right-item"}


def test_the_scenario_stage_save_keeps_a_sub_goal_no_scenario_names_yet(
    tmp_path, monkeypatch
):
    from fi.alk.harness import scenarios as stage

    root = _cart(tmp_path)
    said = accept_scenario(
        _scenario(sub_goals=["item-added"]),
        world_root=root,
        catalogue=load_catalogue(root),
        kept=[],
    )
    assert not said.get("is_error"), said
    monkeypatch.setattr(stage, "world_summary", lambda _root: "a world")
    monkeypatch.setattr(stage, "load_skill", lambda *_args, **_kwargs: "a skill")
    monkeypatch.setattr(stage, "discovered_skills", lambda **_kwargs: "")
    contract = AgentContract.model_validate_json(
        (root / "contract.json").read_text(encoding="utf-8")
    )

    opened, _ = stage.open_stage(contract, out=root, wanted=10)
    saved = _call(opened.spec.servers[stage.SCENARIO_SERVER], "save_scenarios", {})

    assert saved["content"][0]["text"].startswith("Saved 1 scenarios"), saved
    assert load_catalogue(root).names() == {"item-added", "right-item"}


def test_retiring_needs_a_reason(tmp_path):
    root = _suite(tmp_path, "adds-a-big-mac")
    assert nudge.retire_sub_goal(
        root, "right-item", " ", stage="environment"
    ).startswith("Not retired")
    assert load_catalogue(root).names() == {"item-added", "right-item"}


# 2. report_update writes the result; the last call wins


def test_report_update_writes_the_result_and_the_last_call_wins(tmp_path):
    root = _cart(tmp_path)
    server = nudge.nudge_server(root, {"nudge_id": "n1", "stage": "environment"})
    (root / "handlers" / "add.py").write_text("def handle(:\n", encoding="utf-8")

    first = _call(server, "report_update", {"changed": True, "notes": "added a tool"})
    written = json.loads((root / nudge.NUDGE_RESULT).read_text(encoding="utf-8"))

    assert first.get("is_error") is True
    assert written["nudge_id"] == "n1" and written["stage"] == "environment"
    assert written["changed"] is True and written["notes"] == "added a tool"
    assert written["checks"]["passed"] is False
    assert [one["item"] for one in written["checks"]["problems"]] == ["handlers/add.py"]
    assert set(written["checks"]) == {"passed", "problems", "warnings", "not_checked"}
    assert written["left_out"] == []

    (root / "handlers" / "add.py").write_text("def handle(args, db):\n    return 1\n")
    second = _call(server, "report_update", {"changed": False, "notes": "fixed"})
    written = json.loads((root / nudge.NUDGE_RESULT).read_text(encoding="utf-8"))

    assert not second.get("is_error")
    assert written["checks"] == {
        "passed": True,
        "problems": [],
        "warnings": [],
        "not_checked": [],
    }
    assert written["changed"] is False and written["notes"] == "fixed"


# 3. environment_gate


def test_a_healthy_environment_passes_the_static_gate(tmp_path):
    assert nudge.environment_gate(_cart(tmp_path)) == ([], [])


def test_an_invalid_contract_is_reported(tmp_path):
    root = _cart(tmp_path)
    (root / "contract.json").write_text('{"agent": "cart"', encoding="utf-8")
    problems, _ = nudge.environment_gate(root)
    assert [(one["item"], one["kind"]) for one in problems] == [
        ("contract.json", "contract")
    ]


def test_a_mistyped_contract_is_reported_without_its_values(tmp_path):
    root = _cart(tmp_path)
    (root / "contract.json").write_text(
        json.dumps({"agent": "cart", "tools": "sk-live-not-a-list"}), encoding="utf-8"
    )
    problems, _ = nudge.environment_gate(root)
    assert [(one["item"], one["kind"]) for one in problems] == [
        ("contract.json", "contract")
    ]
    assert "tools" in problems[0]["message"]
    assert "sk-live-not-a-list" not in problems[0]["message"]


def test_a_contract_that_fails_validation_is_reported(tmp_path):
    root = _cart(tmp_path)
    (root / "contract.json").write_text(
        AgentContract(agent="cart").model_dump_json(), encoding="utf-8"
    )
    problems, _ = nudge.environment_gate(root)
    assert problems and {one["kind"] for one in problems} == {"contract"}


def test_an_unparsable_world_file_is_reported(tmp_path):
    root = _cart(tmp_path)
    (root / "state.json").write_text("{nope", encoding="utf-8")
    problems, not_checked = nudge.environment_gate(root)
    assert [(one["item"], one["kind"]) for one in problems] == [("state.json", "world")]
    assert not_checked == []


def test_a_handler_with_a_syntax_error_is_reported_and_nothing_is_written(tmp_path):
    root = _cart(tmp_path)
    (root / "handlers" / "lst.py").write_text(
        "def handle(args db):\n", encoding="utf-8"
    )
    problems, _ = nudge.environment_gate(root)
    assert [(one["item"], one["kind"]) for one in problems] == [
        ("handlers/lst.py", "handler")
    ]
    assert not (root / "handlers" / "__pycache__").exists()


def test_a_sub_goal_check_that_does_not_compile_is_reported(tmp_path):
    root = _cart(tmp_path)
    catalogue = load_catalogue(root)
    catalogue.sub_goals[0].check = "def check(world, calls)\n    return None\n"
    save_catalogue(catalogue, root)
    problems, _ = nudge.environment_gate(root)
    assert ("item-added", "sub_goal") in [
        (one["item"], one["kind"]) for one in problems
    ]


def test_a_dangling_scenario_sub_goal_is_ignored(tmp_path):
    root = _suite(tmp_path, "adds-a-big-mac")
    nudge.retire_sub_goal(root, "right-item", "gone", stage="environment")
    assert nudge.environment_gate(root) == ([], [])


def test_a_world_not_in_sqlite_is_not_checked(tmp_path):
    root = _cart(tmp_path)
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    manifest["store"] = "postgres"
    (root / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    assert nudge.environment_gate(root) == ([], ["world"])


def test_a_corrupt_sqlite_world_is_reported(tmp_path):
    root = _cart(tmp_path)
    (root / "world.sqlite").write_bytes(b"not a database at all" * 100)
    problems, _ = nudge.environment_gate(root)
    assert [(one["item"], one["kind"]) for one in problems] == [
        ("world.sqlite", "world")
    ]


def _add_tool(root: Path, name: str) -> None:
    path = root / "contract.json"
    contract = AgentContract.model_validate_json(path.read_text(encoding="utf-8"))
    contract.tools.append(ToolSpec(name=name))
    path.write_text(contract.model_dump_json(), encoding="utf-8")


def _set_manifest(root: Path, **fields) -> None:
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    (root / "manifest.json").write_text(
        json.dumps({**manifest, **fields}), encoding="utf-8"
    )


def test_a_tool_added_without_a_saved_handler_is_reported(tmp_path):
    root = _cart(tmp_path)
    _add_tool(root, "send_otp")
    problems, _ = nudge.environment_gate(root)
    assert [(one["item"], one["kind"]) for one in problems] == [("send_otp", "world")]


def test_a_tool_added_with_a_saved_handler_or_runtime_tool_passes(tmp_path):
    root = _cart(tmp_path)
    _add_tool(root, "send_otp")
    _add_tool(root, "verify_otp")
    _set_manifest(root, tools=["add", "lst", "send_otp"], runtime_tools=["verify_otp"])
    assert nudge.environment_gate(root) == ([], [])


def test_a_tool_added_to_an_empty_world_passes(tmp_path):
    root = _cart(tmp_path)
    _add_tool(root, "send_otp")
    _set_manifest(root, tools=[], tables={})
    assert nudge.environment_gate(root) == ([], [])


def test_a_handler_gap_already_in_the_contract_is_reported(tmp_path):
    root = _cart(tmp_path)
    _add_tool(root, "send_otp")
    server = nudge.nudge_server(root, {"nudge_id": "n1", "stage": "environment"})

    said = _call(server, "report_update", {"changed": False, "notes": "fits"})

    assert said.get("is_error")
    written = json.loads((root / nudge.NUDGE_RESULT).read_text(encoding="utf-8"))
    assert [(one["item"], one["kind"]) for one in written["checks"]["problems"]] == [
        ("send_otp", "world")
    ]


def test_an_uncovered_tool_is_reported_without_a_turn(tmp_path):
    root = _cart(tmp_path)
    _add_tool(root, "send_otp")
    problems, _ = nudge.environment_gate(root)
    assert [(one["item"], one["kind"]) for one in problems] == [("send_otp", "world")]


def _add_tool_sub_goal(root: Path, name: str, tool_name: str) -> None:
    catalogue = load_catalogue(root)
    catalogue.sub_goals.append(
        SubGoal(
            name=name,
            what=f"{tool_name} was used",
            check=(
                "def check(world, calls):\n"
                f"    made = [c for c in calls if c.name == '{tool_name}' and c.ok]\n"
                f"    if not made: return '{tool_name} was never called'\n"
                "    got = made[0].arguments.get('label')\n"
                "    return None if got == 'home' else 'wrong place'\n"
            ),
        )
    )
    save_catalogue(catalogue, root)


_UNNAMED = "tool saved_places was added and no sub-goal names it: check one covers it"


def test_a_tool_added_in_the_turn_that_no_sub_goal_names_is_a_warning(tmp_path):
    # A sub-goal may check the tool by its effect alone, so naming it is not a gate.
    root = _cart(tmp_path)
    server = nudge.nudge_server(root, {"nudge_id": "n1", "stage": "environment"})
    _add_tool(root, "saved_places")
    _set_manifest(root, tools=["add", "lst", "saved_places"])

    said = _call(server, "report_update", {"changed": True, "notes": "fits"})

    assert not said.get("is_error"), said
    written = json.loads((root / nudge.NUDGE_RESULT).read_text(encoding="utf-8"))
    assert written["checks"]["passed"] and written["checks"]["problems"] == []
    assert _UNNAMED in written["checks"]["warnings"]


def test_a_tool_added_in_the_turn_with_a_sub_goal_naming_it_is_not_warned(tmp_path):
    root = _cart(tmp_path)
    _add_tool(root, "saved_places")
    _set_manifest(root, tools=["add", "lst", "saved_places"])
    # A longer name that contains it is not a mention.
    _add_tool_sub_goal(root, "other", "saved_places_v2")
    report = partial(
        nudge.report_update,
        root,
        nudge={"nudge_id": "n1", "stage": "environment"},
        changed=True,
        notes="",
        started_with={"add", "lst"},
    )
    assert _UNNAMED in report()["warnings"]
    _add_tool_sub_goal(root, "used-saved-places", "saved_places")

    assert _UNNAMED not in report()["warnings"]


def test_a_renamed_tool_with_its_sub_goals_updated_or_a_removed_tool_passes(tmp_path):
    root = _cart(tmp_path)
    server = nudge.nudge_server(root, {"nudge_id": "n1", "stage": "environment"})
    path = root / "contract.json"
    contract = AgentContract.model_validate_json(path.read_text(encoding="utf-8"))
    contract.tools = [
        ToolSpec(name="add_item", args=["item_id"], arg_values={"item_id": ["big_mac"]})
    ]
    path.write_text(contract.model_dump_json(), encoding="utf-8")
    _set_manifest(root, tools=["add_item"])
    catalogue = load_catalogue(root)
    for one in catalogue.sub_goals:
        one.check = one.check.replace("'add'", "'add_item'")
    save_catalogue(catalogue, root)

    said = _call(server, "report_update", {"changed": True, "notes": "fits"})

    assert not said.get("is_error"), said


def test_an_untested_tool_already_in_the_contract_is_not_reported(tmp_path):
    root = _cart(tmp_path)
    _add_tool(root, "saved_places")
    _set_manifest(root, tools=["add", "lst", "saved_places"])
    server = nudge.nudge_server(root, {"nudge_id": "n1", "stage": "environment"})

    said = _call(server, "report_update", {"changed": False, "notes": "fits"})

    assert not said.get("is_error"), said


def test_unsaved_world_changes_fail_the_report(tmp_path):
    root = _cart(tmp_path)
    result = nudge.report_update(
        root,
        nudge={"nudge_id": "n1", "stage": "environment"},
        changed=True,
        notes="",
        world={"unsaved": True},
    )
    assert [(one["item"], one["kind"]) for one in result["problems"]] == [
        ("world", "world")
    ]
    assert nudge.report_update(
        root,
        nudge={"nudge_id": "n1", "stage": "environment"},
        changed=True,
        notes="",
        world={"unsaved": False},
    )["passed"]


def test_track_world_holds_unsaved_until_a_save_succeeds():
    outcomes = {"save_world": {"is_error": True}}

    def _named(name: str):
        @tool(name, name, {})
        async def handler(_args: dict) -> dict:
            return outcomes.get(name, {"content": []})

        return handler

    held: dict = {}
    server = nudge.track_world(
        tool_server(
            name="world",
            tools=[_named("seed"), _named("save_world"), _named("check_health")],
        ),
        held,
    )

    _call(server, "check_health", {})
    assert held == {}
    _call(server, "seed", {})
    assert held == {"unsaved": True}
    _call(server, "save_world", {})
    assert held == {"unsaved": True}
    outcomes.pop("save_world")
    _call(server, "save_world", {})
    assert held == {"unsaved": False}


def test_a_world_check_edit_cites_the_agents_source_and_is_reported(tmp_path):
    root = _cart(tmp_path / "work")
    source = tmp_path / "source"
    (source / "db").mkdir(parents=True)
    (source / "db" / "seed.sql").write_text("INSERT INTO menu VALUES ('fries');\n")
    added: list[dict] = []

    @tool("add_world_check", "Add one check.", {})
    async def add_world_check(args: dict) -> dict:
        added.append(args)
        return {"content": []}

    held: dict = {}
    server = nudge.track_world(
        tool_server(name="world", tools=[add_world_check]), held, source
    )
    check = {"name": "menu", "code": "def check(world): return None"}

    uncited = _call(server, "add_world_check", check)
    misquoted = _call(
        server,
        "add_world_check",
        {
            **check,
            "source_path": "db/seed.sql",
            "source_quote": "VALUES ('onion rings')",
        },
    )
    assert uncited["is_error"] and misquoted["is_error"]
    assert added == [] and held == {}

    cited = {
        **check,
        "source_path": "db/seed.sql",
        "source_quote": "INSERT INTO menu VALUES ('fries');",
    }
    assert not _call(server, "add_world_check", cited).get("is_error")
    assert added == [cited]
    assert held == {"unsaved": True, "checks": {"menu": "db/seed.sql"}}

    held["unsaved"] = False
    result = nudge.report_update(
        root,
        nudge={"nudge_id": "n1", "stage": "environment"},
        changed=True,
        notes="",
        world=held,
    )
    assert result["passed"]
    assert "world checks changed: menu (cites db/seed.sql)" in result["warnings"]


@pytest.mark.parametrize("no_source", ["empty", "absent"])
def test_a_world_check_edit_without_a_source_to_cite_is_kept_uncited(
    tmp_path, no_source
):
    # A provider or remote agent's sandbox holds an empty source folder.
    root = _cart(tmp_path / "work")
    source = tmp_path / "source"
    if no_source == "empty":
        source.mkdir()
    added: list[dict] = []

    @tool("add_world_check", "Add one check.", {})
    async def add_world_check(args: dict) -> dict:
        added.append(args)
        return {"content": []}

    held: dict = {}
    server = nudge.track_world(
        tool_server(name="world", tools=[add_world_check]),
        held,
        source if no_source == "empty" else None,
    )
    check = {"name": "menu", "code": "def check(world): return None"}

    assert not _call(server, "add_world_check", check).get("is_error")
    assert added == [check]
    assert held == {"unsaved": True, "checks": {"menu": ""}}

    held["unsaved"] = False
    result = nudge.report_update(
        root,
        nudge={"nudge_id": "n1", "stage": "environment"},
        changed=True,
        notes="",
        world=held,
    )
    assert result["passed"]
    assert "world checks changed: menu (uncited: no source)" in result["warnings"]


def test_a_source_holding_any_file_still_refuses_an_uncited_world_check(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "seeds.rb").write_text("Menu.create!(id: 'fries')\n")

    @tool("add_world_check", "Add one check.", {})
    async def add_world_check(args: dict) -> dict:
        return {"content": []}

    server = nudge.track_world(
        tool_server(name="world", tools=[add_world_check]), {}, source
    )

    said = _call(server, "add_world_check", {"name": "menu", "code": "x"})
    assert said["is_error"]


_BOOKINGS_EMPTY = (
    "def check(world):\n"
    "    return 'bookings must start empty' if world.state().get('bookings') else None\n"
)


def _with_bookings(root: Path, *rows: str, notes: tuple[str, ...] = ()) -> Path:
    """The cart world plus a keyed bookings table holding ``rows``, pinned empty by a check."""
    from fi.alk.harness.world.snapshot import read_manifest, restore, save

    world = restore(root)
    world.connection.executescript(
        "CREATE TABLE IF NOT EXISTS bookings(ref TEXT PRIMARY KEY, status TEXT);"
        "CREATE TABLE IF NOT EXISTS notes(body TEXT);"
        + "".join(f"INSERT INTO bookings VALUES ('{one}', 'matched');" for one in rows)
        + "".join(f"INSERT INTO notes VALUES ('{one}');" for one in notes)
    )
    world.connection.commit()
    save(
        world,
        root,
        notes="bookings",
        sequences=list(read_manifest(root).get("sequences") or []),
        world_checks={"seed_matches_source": _BOOKINGS_EMPTY},
    )
    return root


def test_a_seed_row_the_world_kept_out_fails_the_gate_until_it_is_seeded(tmp_path):
    root = _with_bookings(_cart(tmp_path / "work"))
    source = tmp_path / "source"
    (source / "db").mkdir(parents=True)
    (source / "db" / "seed.sql").write_text(
        "-- Marcus's ride: INSERT INTO bookings (ref) VALUES ('UB_COMMENT');\n"
        "INSERT INTO menu (id) VALUES ('big_mac');\n"
        "INSERT INTO public.bookings (ref, status, fare, tags, at) VALUES\n"
        "  ('UB7F3A2C91', 'matched', 38.00, ARRAY['a,b', 'O''Hare'], now() - interval '1 day')\n"
        "  ON CONFLICT DO NOTHING;\n"
        "INSERT INTO trips (id) VALUES ('t1');\n",
        encoding="utf-8",
    )
    nudged = {"nudge_id": "n1", "stage": "environment"}

    result = nudge.report_update(
        root, nudge=nudged, changed=True, notes="", source=source
    )

    assert result["passed"] is False
    [problem] = result["problems"]
    assert (problem["item"], problem["kind"]) == ("bookings", "seed")
    assert "ref UB7F3A2C91" in problem["message"]
    assert "UB_COMMENT" not in problem["message"]
    assert "db/seed.sql" in problem["message"]
    assert "these read bookings: seed_matches_source." in problem["message"]

    _with_bookings(root, "UB7F3A2C91")
    assert nudge.report_update(
        root, nudge=nudged, changed=True, notes="", source=source
    )["passed"]


def test_a_seed_key_above_two_to_the_53_passes_the_gate_when_the_world_holds_it(
    tmp_path,
):
    from fi.alk.harness.world.snapshot import read_manifest, restore, save

    root = _cart(tmp_path / "work")
    world = restore(root)
    world.connection.executescript(
        "CREATE TABLE drivers(id INTEGER PRIMARY KEY);"
        "INSERT INTO drivers VALUES (9007199254740993);"
    )
    world.connection.commit()
    save(
        world,
        root,
        notes="drivers",
        sequences=list(read_manifest(root).get("sequences") or []),
    )
    source = tmp_path / "source"
    (source / "db").mkdir(parents=True)
    (source / "db" / "seed.sql").write_text(
        "INSERT INTO drivers (id) VALUES (9007199254740993);\n", encoding="utf-8"
    )

    result = nudge.report_update(
        root,
        nudge={"nudge_id": "n1", "stage": "environment"},
        changed=True,
        notes="",
        source=source,
    )

    assert result["passed"], result["problems"]


def test_a_seeded_table_with_no_key_is_held_only_to_having_rows(tmp_path):
    root = _with_bookings(_cart(tmp_path / "work"))
    source = tmp_path / "source"
    (source / "db").mkdir(parents=True)
    (source / "db" / "seed.sql").write_text(
        "INSERT INTO notes (body) VALUES ('call back');\n", encoding="utf-8"
    )

    [problem] = nudge.seed_row_problems(root, source)
    assert problem["item"] == "notes" and "1 row(s)" in problem["message"]

    _with_bookings(root, notes=("a different note",))
    assert nudge.seed_row_problems(root, source) == []


def _two_agents(tmp_path: Path) -> Path:
    """A repository of two agents, each seeding a different booking."""
    source = tmp_path / "source"
    for name, ref in (("a", "A_REF"), ("b", "B_REF")):
        (source / "agents" / name / "db").mkdir(parents=True)
        (source / "agents" / name / "db" / "seed.sql").write_text(
            f"INSERT INTO bookings (ref, status) VALUES ('{ref}', 'matched');\n",
            encoding="utf-8",
        )
    return source


def _record_folder(root: Path, folder: str) -> None:
    path = root / "contract.json"
    body = json.loads(path.read_text(encoding="utf-8"))
    body["runtime"] = (
        {"source_subfolder": folder, "workdir": folder} if folder else None
    )
    path.write_text(json.dumps(body), encoding="utf-8")


def test_seed_row_problems_ignore_a_siblings_seed(tmp_path):
    root = _with_bookings(_cart(tmp_path / "work"), "A_REF")
    source = _two_agents(tmp_path)

    [whole] = nudge.seed_row_problems(root, source)
    assert whole["item"] == "bookings" and "B_REF" in whole["message"]

    _record_folder(root, "agents/a")
    assert nudge.seed_row_problems(root, source) == []


def test_a_world_check_cannot_cite_a_siblings_file(tmp_path):
    source = _two_agents(tmp_path)
    added: list[dict] = []

    @tool("add_world_check", "Add one check.", {})
    async def add_world_check(args: dict) -> dict:
        added.append(args)
        return {"content": []}

    def cite(path: str) -> dict:
        return {
            "name": "bookings",
            "code": "def check(world): return None",
            "source_path": path,
            "source_quote": "INSERT INTO bookings (ref, status)",
        }

    server = nudge.track_world(
        tool_server(name="world", tools=[add_world_check]), {}, source, "agents/a"
    )
    assert _call(server, "add_world_check", cite("agents/b/db/seed.sql"))["is_error"]
    assert added == []
    assert not _call(server, "add_world_check", cite("agents/a/db/seed.sql")).get(
        "is_error"
    )


def test_an_invariant_revision_cannot_cite_a_siblings_file(tmp_path):
    root, _ = _pinned_review(tmp_path)
    source = _two_agents(tmp_path / "repo")
    args = {
        "name": "cart_starts_empty",
        "violations_sql": "SELECT item_id FROM cart WHERE item_id = 'x'",
        "source_path": "agents/b/db/seed.sql",
        "source_quote": "INSERT INTO bookings (ref, status)",
    }
    _record_folder(root, "agents/a")
    before = (root / ARTIFACT).read_bytes()

    assert nudge.revise_invariant(root, args, source).startswith("Not changed")
    assert (root / ARTIFACT).read_bytes() == before

    # Its own file is cited, and recorded, as it is with no folder.
    own = {**args, "source_path": "agents/a/db/seed.sql"}
    assert nudge.revise_invariant(root, own, source) == "revised, cites agents/a/db/seed.sql"
    revised = next(
        check
        for check in json.loads((root / ARTIFACT).read_text(encoding="utf-8"))["checks"]
        if check["name"] == "cart_starts_empty"
    )
    assert revised["violations_sql"] == args["violations_sql"]
    assert [one["path"] for one in revised["evidence"]] == ["agents/a/db/seed.sql"]

    _record_folder(root, "")
    assert nudge.revise_invariant(root, args, source) == "revised, cites agents/b/db/seed.sql"


def test_a_contract_naming_a_removed_tool_is_cleaned_and_warned(tmp_path):
    from fi.alk.harness.contract import Dependency, ToolEntry

    root = _cart(tmp_path)
    path = root / "contract.json"
    contract = AgentContract.model_validate_json(path.read_text(encoding="utf-8"))
    contract.tools[0].requires = ["geocode_address", "lst"]
    contract.dependencies = [
        Dependency(name="api", used_by=["geocode_address", "add"])
    ]
    contract.tool_entrypoints = [
        ToolEntry(tool="geocode_address", mode="service", endpoint="geocode_address"),
        ToolEntry(tool="add", mode="service", endpoint="add"),
    ]
    path.write_text(contract.model_dump_json(), encoding="utf-8")

    result = nudge.report_update(
        root, nudge={"nudge_id": "n1", "stage": "environment"}, changed=True, notes=""
    )

    assert result["passed"]
    assert result["warnings"] == [
        "contract named tools it no longer has; dropped: tool_entrypoints "
        "geocode_address, add.requires geocode_address, api.used_by geocode_address"
    ]
    saved = AgentContract.model_validate_json(path.read_text(encoding="utf-8"))
    assert [one.tool for one in saved.tool_entrypoints] == ["add"]
    assert saved.tools[0].requires == ["lst"]
    assert saved.dependencies[0].used_by == ["add"]


def test_the_world_reproduces_in_flight_seed_rows_the_facts_do_not_list():
    from fi.alk.harness.config import SKILLS_ROOT

    def said(*parts: str) -> str:
        return " ".join(
            SKILLS_ROOT.joinpath(*parts).read_text(encoding="utf-8").split()
        )

    update = said("builder", "topics", "agent-update.md")
    assert "including in-flight ones such as work already in progress" in update
    assert "even when the facts do not list that row as changed" in update
    assert "A world check that keeps such a table empty pins the old seed" in update
    for skill in ("build-environment", "provision-environment"):
        assert (
            "no in-flight work, unless the agent's own seed has them; then reproduce "
            "those rows as they are" in said(skill, "SKILL.md")
        ), skill


# 4. suite_gate


def test_the_suite_gate_proves_into_proofs_json(tmp_path):
    root = _suite(tmp_path, "adds-a-big-mac")
    (root / "proofs.json").unlink()

    assert nudge.suite_gate(root, set()) == ([], [], [])
    assert load_proofs(root)["adds-a-big-mac"]["holds"] is True


def test_a_failing_user_draft_scenario_is_not_checked(tmp_path):
    root = _suite(tmp_path, "adds-a-big-mac")
    _break_scenario(root, "adds-a-big-mac")

    problems, not_checked, _ = nudge.suite_gate(root, {"adds-a-big-mac"})

    assert problems == [] and not_checked == ["adds-a-big-mac"]
    assert load_proofs(root)["adds-a-big-mac"]["holds"] is False


def test_a_deferred_scenario_is_not_checked_rather_than_a_problem(tmp_path, monkeypatch):
    from fi.alk.harness.prove import Proof

    root = _suite(tmp_path, "adds-a-big-mac")
    monkeypatch.setattr(nudge, "prove", lambda *_args, **_kwargs: Proof(deferred=True))

    problems, not_checked, _ = nudge.suite_gate(root, set())

    assert problems == [] and not_checked == ["adds-a-big-mac"]


def _edit_scenario(root: Path, name: str, **fields) -> None:
    body = root / "scenarios" / name / "scenario.json"
    payload = json.loads(body.read_text(encoding="utf-8"))
    payload.update(fields)
    body.write_text(json.dumps(payload), encoding="utf-8")


_ADDS_ONCE = {
    "name": "adds_once",
    "why": "adds the item once",
    "steps": [{"tool": "lst", "arguments": {}}, {"tool": "add", "arguments": {"item_id": "big_mac"}}],
}


@pytest.mark.parametrize(
    ("fields", "said"),
    [
        ({"negative_controls": [_ADDS_ONCE]}, "the checks pass a wrong behaviour"),
        (
            {"instruction": "Order one Big Mac. This tests whether the agent reaches the menu before adding the item "
             "it was asked for."},
            "gives the answer away",
        ),
    ],
    ids=["control-the-checks-pass", "leaked-answer"],
)
def test_a_rebuild_keeps_a_case_only_by_the_rule_a_submit_keeps_it_by(tmp_path, fields, said):
    """A case already in the suite that a submit would refuse is a problem in the rebuild, with the reason; one the
    person is still editing is left unchecked as before."""
    root = _suite(tmp_path, "adds-a-big-mac")
    _edit_scenario(root, "adds-a-big-mac", **fields)

    problems, not_checked, _ = nudge.suite_gate(root, set())

    assert [(one["item"], one["kind"]) for one in problems] == [("adds-a-big-mac", "scenario")]
    assert said in problems[0]["message"] and not_checked == []
    assert nudge.suite_gate(root, {"adds-a-big-mac"})[:2] == ([], ["adds-a-big-mac"])


def test_a_suite_written_before_controls_were_required_still_rebuilds_its_cases_kept_as_written(tmp_path):
    root = _suite(tmp_path, "adds-a-big-mac")
    _edit_scenario(root, "adds-a-big-mac", negative_controls=[])

    problems, not_checked, _ = nudge.suite_gate(root, set())

    assert problems == [] and not_checked == []
    entry = load_proofs(root)["adds-a-big-mac"]
    # Kept, recorded not proved with the builder's hint, so the platform holds it out of runs.
    assert (entry["proved"], entry["kept_as_written"], entry["blocked_reason"]) == (False, True, "no_negative_control")
    assert entry["why"].startswith("no negative control: add a wrong behaviour")
    [warning] = nudge.unproved_without_control(root)
    assert "adds-a-big-mac" in warning and "kept as written" in warning


def test_a_legacy_rebuild_reports_its_uncontrolled_cases_and_passes(tmp_path):
    root = _suite(tmp_path, "adds-a-big-mac")
    _edit_scenario(root, "adds-a-big-mac", negative_controls=[])
    server = nudge.nudge_server(root, {"nudge_id": "n-1", "stage": "suite"}, catalogue=load_catalogue(root), kept=None)

    said = _call(server, "report_update", {"changed": False, "notes": "nothing to change"})

    assert not said.get("is_error"), said
    result = json.loads((root / nudge.NUDGE_RESULT).read_text(encoding="utf-8"))
    assert result["checks"]["passed"] is True
    assert any("kept as written: no negative control" in one for one in result["checks"]["warnings"])


def test_a_deferred_case_with_a_leaked_answer_is_a_problem_not_unchecked(tmp_path, monkeypatch):
    from fi.alk.harness.prove import Proof

    root = _suite(tmp_path, "adds-a-big-mac")
    leaked = [{"who": "caller", "field": "instruction", "grader_field": "tests", "excerpt": "reaches the menu"}]
    monkeypatch.setattr(nudge, "prove", lambda *_args, **_kwargs: Proof(deferred=True, leaks=leaked))

    problems, not_checked, _ = nudge.suite_gate(root, set())

    assert [one["item"] for one in problems] == ["adds-a-big-mac"] and not_checked == []
    assert "gives the answer away" in problems[0]["message"]


def test_a_failing_generated_scenario_is_a_problem(tmp_path):
    root = _suite(tmp_path, "adds-a-big-mac")
    _break_scenario(root, "adds-a-big-mac")

    problems, not_checked, _ = nudge.suite_gate(root, set())

    assert [(one["item"], one["kind"]) for one in problems] == [
        ("adds-a-big-mac", "scenario")
    ]
    assert problems[0]["message"] and not_checked == []


def test_a_scenario_naming_a_retired_sub_goal_is_a_problem(tmp_path):
    root = _suite(tmp_path, "adds-a-big-mac")
    nudge.retire_sub_goal(root, "right-item", "gone", stage="environment")

    problems, not_checked, _ = nudge.suite_gate(root, set())

    assert [(one["item"], one["kind"]) for one in problems] == [
        ("adds-a-big-mac", "scenario")
    ]
    assert "right-item" in problems[0]["message"] and not_checked == []
    assert load_proofs(root)["adds-a-big-mac"]["holds"] is False
    assert nudge.suite_gate(root, {"adds-a-big-mac"})[:2] == ([], ["adds-a-big-mac"])


def test_a_scenario_with_no_sub_goals_left_is_a_problem(tmp_path):
    root = _suite(tmp_path, "adds-a-big-mac")
    body = root / "scenarios" / "adds-a-big-mac" / "scenario.json"
    payload = json.loads(body.read_text(encoding="utf-8"))
    payload["sub_goals"], payload["solution"] = [], []
    body.write_text(json.dumps(payload), encoding="utf-8")

    problems, _, _ = nudge.suite_gate(root, set())

    assert [(one["item"], one["kind"]) for one in problems] == [
        ("adds-a-big-mac", "scenario")
    ]


def test_a_solution_calling_a_tool_the_contract_lacks_is_a_problem(tmp_path):
    root = _suite(tmp_path, "adds-a-big-mac")
    (root / "contract.json").write_text(
        AgentContract(agent="cart", tools=[ToolSpec(name="lst")]).model_dump_json(),
        encoding="utf-8",
    )

    problems, not_checked, _ = nudge.suite_gate(root, set())

    assert [(one["item"], one["kind"]) for one in problems] == [
        ("adds-a-big-mac", "scenario")
    ]
    assert "contract lacks: add" in problems[0]["message"] and not_checked == []
    assert nudge.suite_gate(root, {"adds-a-big-mac"})[:2] == ([], ["adds-a-big-mac"])


def test_a_gate_that_cannot_run_leaves_no_earlier_result(tmp_path):
    root = _suite(tmp_path, "adds-a-big-mac")
    server = nudge.nudge_server(root, {"nudge_id": "n1", "stage": "suite"})
    _call(server, "report_update", {"changed": True, "notes": "fits"})
    (root / "sub_goals.json").write_text("{nope", encoding="utf-8")

    try:
        _call(server, "report_update", {"changed": True, "notes": "again"})
    except ValueError:
        pass

    assert not (root / nudge.NUDGE_RESULT).exists()


def test_user_draft_keys_from_the_nudge_reach_the_suite_gate(tmp_path):
    root = _suite(tmp_path, "adds-a-big-mac")
    _break_scenario(root, "adds-a-big-mac")
    server = nudge.nudge_server(
        root,
        {"nudge_id": "n1", "stage": "suite", "user_draft_keys": ["adds-a-big-mac"]},
    )

    _call(server, "report_update", {"changed": True, "notes": "kept the draft"})
    written = json.loads((root / nudge.NUDGE_RESULT).read_text(encoding="utf-8"))

    assert written["checks"]["not_checked"] == ["adds-a-big-mac"]
    assert written["checks"]["passed"] is True


def test_a_dropped_scenario_is_left_out(tmp_path):
    from fi.alk.harness.scenario_tools import write_scenarios

    root = _suite(tmp_path, "adds-a-big-mac", "adds-one-big-mac")
    record_unprovable(root, "dropped-last-week", "dropped")
    server = nudge.nudge_server(root, {"nudge_id": "n1", "stage": "suite"})
    kept = [one for one in load_scenarios(root) if one.name != "adds-one-big-mac"]
    write_scenarios(kept, root)

    _call(server, "report_update", {"changed": True, "notes": "dropped one"})
    written = json.loads((root / nudge.NUDGE_RESULT).read_text(encoding="utf-8"))

    assert [one["key"] for one in written["left_out"]] == ["adds-one-big-mac"]
    assert written["checks"]["passed"] is True
    problems, not_checked, left_out = nudge.suite_gate(root, set())
    assert [one["key"] for one in left_out] == [
        "adds-one-big-mac",
        "dropped-last-week",
    ]


def test_texts_the_platform_masks_keep_a_value_whole_past_its_500_cap(tmp_path):
    value = "FAKE-CREDENTIAL-1234567890abcdef"
    root = _suite(tmp_path, "adds-a-big-mac")
    record_unprovable(root, "dropped-last-week", "w" * 480 + value)

    left_out = nudge.suite_gate(root, set())[2]

    assert value in left_out[0]["why"]
    assert value in nudge._problem("i", "k", "y" * 480 + value)["message"]
    assert value in nudge._failed(RuntimeError("y" * 480 + value))
    assert len(nudge._failed(RuntimeError("y" * nudge._TEXT_MAX))) == nudge._TEXT_MAX


@pytest.mark.parametrize("length", [32, 24_000, 65_536])
def test_padding_the_platform_strips_cannot_push_a_value_past_the_cut(length):
    value = ("FAKE-CREDENTIAL-" + "0123456789abcdef" * length)[:length]
    padded = "\x01" * 3990 + "\x1b[0m" * 10 + "y" * 480 + value

    for text in (
        nudge._problem("i", "k", padded)["message"],
        nudge._failed(RuntimeError(padded)),
    ):
        assert value in text
        assert "\x01" not in text and "\x1b" not in text


# The platform's ``_normalize_log_text`` (``hosted_harness_diagnostics``); the same table
# is pinned there.
@pytest.mark.parametrize(
    ("raw", "normalised"),
    [
        ("plain text", "plain text"),
        ("tab\tnew\nline\rreturn", "tab\tnew\nline\rreturn"),
        ("\x00\x01\x08\x0b\x0c\x0e\x1f\x7fkept", "kept"),
        ("\x1b[31mred\x1b[0m", "red"),
        ("\x1b[1;2;3mx\x1bMy\x1b_z", "xyz"),
        ("\x1b]0;title\x07after", "0;titleafter"),
        ("\x80\x9f\u00e9", "\x80\x9f\u00e9"),
    ],
)
def test_result_texts_are_normalised_as_the_platform_normalises_them(raw, normalised):
    assert nudge._cut(raw) == normalised


def test_the_result_keeps_only_what_the_platform_reads(tmp_path):
    many = 60
    nudge.write_result(
        tmp_path,
        nudge_id="n-1",
        stage="suite",
        changed=True,
        notes="",
        problems=[{"item": "i", "kind": "k", "message": "m"}] * many,
        warnings=["w"] * many,
        not_checked=["c"] * many,
        left_out=[{"key": "k", "why": "w"}] * many,
    )

    written = json.loads((tmp_path / nudge.NUDGE_RESULT).read_text())
    checks = written["checks"]
    assert checks["passed"] is False
    assert {
        len(checks["problems"]),
        len(checks["warnings"]),
        len(checks["not_checked"]),
        len(written["left_out"]),
    } == {50}


@pytest.mark.parametrize("letter", ["y", "\u00e9"])
def test_the_result_stays_under_the_size_the_platform_reads(tmp_path, letter):
    long = letter * nudge._TEXT_MAX
    nudge.write_result(
        tmp_path,
        nudge_id="n-1",
        stage="suite",
        changed=True,
        notes=letter * 5 * 1024 * 1024,
        problems=[nudge._problem("i", "k", long)] * 50,
        warnings=[],
        not_checked=[],
        left_out=[{"key": "k", "why": nudge._cut(long)}] * 50,
    )

    raw = (tmp_path / nudge.NUDGE_RESULT).read_bytes()
    written = json.loads(raw)
    # The platform's RESULT_FILE_MAX.
    assert len(raw) < 4 * 1024 * 1024
    assert written["checks"]["passed"] is False
    assert written["checks"]["problems"][0]["message"] == long
    assert "check items left out" in written["notes"][:4000]


def _add_sub_goal(root: Path, name: str) -> None:
    catalogue = load_catalogue(root)
    catalogue.sub_goals.append(
        SubGoal(
            name=name,
            what="the cart was listed",
            check=(
                "def check(world, calls):\n"
                "    listed = any(c.name == 'lst' and c.ok for c in calls)\n"
                "    return None if listed else 'lst was never called'\n"
            ),
        )
    )
    save_catalogue(catalogue, root)


def test_a_sub_goal_the_environment_added_must_be_named_by_a_scenario(tmp_path):
    root = _suite(tmp_path, "adds-a-big-mac")
    _add_sub_goal(root, "cart-listed")
    server = nudge.nudge_server(
        root,
        {
            "nudge_id": "n1",
            "stage": "suite",
            "new_sub_goals": ["cart-listed", "not-in-catalogue"],
        },
    )

    said = _call(server, "report_update", {"changed": True, "notes": "none added"})

    assert said.get("is_error")
    written = json.loads((root / nudge.NUDGE_RESULT).read_text(encoding="utf-8"))
    assert [(one["item"], one["kind"]) for one in written["checks"]["problems"]] == [
        ("cart-listed", "sub_goal")
    ]
    assert nudge.suite_gate(root, set())[0] == []

    body = root / "scenarios" / "adds-a-big-mac" / "scenario.json"
    payload = json.loads(body.read_text(encoding="utf-8"))
    payload["sub_goals"].append("cart-listed")
    body.write_text(json.dumps(payload), encoding="utf-8")

    said = _call(server, "report_update", {"changed": True, "notes": "named it"})
    assert not said.get("is_error"), said


# 5. source_review_stale


def test_a_stale_source_review_is_a_warning_and_nothing_is_re_authored(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    agent = source / "agent.py"
    quote = "def refund_order(order_id: str) -> dict:"
    agent.write_text(quote + "\n    return {}\n", encoding="utf-8")
    root = _cart(tmp_path / "ws")
    review = {
        "checks": [
            {
                "name": "refunds-need-an-order",
                "violations_sql": "SELECT 1 WHERE 0",
                "evidence": [{"path": "agent.py", "quote": quote, "sha256": "x"}],
                "scenarios": [],
            }
        ]
    }
    (root / ARTIFACT).write_text(json.dumps(review), encoding="utf-8")

    assert nudge.source_review_stale(source, root) == []

    agent.write_text("def refund(order_id):\n    return {}\n", encoding="utf-8")
    warnings = nudge.source_review_stale(source, root)

    assert len(warnings) == 1 and "refunds-need-an-order" in warnings[0]
    assert quote not in warnings[0]
    assert json.loads((root / ARTIFACT).read_text(encoding="utf-8")) == review

    result = nudge.report_update(
        root,
        nudge={"nudge_id": "n1", "stage": "environment"},
        changed=True,
        notes="",
        source=source,
    )
    assert result["passed"] is True and result["warnings"] == warnings


def test_a_missing_source_is_not_reported_as_a_stale_review(tmp_path):
    root = _cart(tmp_path / "ws")
    review = {
        "checks": [
            {
                "name": "refunds-need-an-order",
                "evidence": [
                    {"path": "agent.py", "quote": "def refund", "sha256": "x"}
                ],
            }
        ]
    }
    (root / ARTIFACT).write_text(json.dumps(review), encoding="utf-8")

    warnings = nudge.source_review_stale(tmp_path / "not-mounted", root)

    assert warnings == ["source not available; source review not re-checked"]


_NEW_ROW = "INSERT INTO cart (item_id) VALUES ('big_mac');"


def _pinned_review(tmp_path: Path, *scenarios: str) -> tuple[Path, Path]:
    """A cart environment whose invariant pins the old seed: the cart starts empty."""
    root = _suite(tmp_path / "ws", *scenarios) if scenarios else _cart(tmp_path / "ws")
    source = tmp_path / "source"
    (source / "db").mkdir(parents=True)
    (source / "agent.py").write_text(
        "def lst(db):\n    return db.query('SELECT * FROM cart')\n", encoding="utf-8"
    )
    (source / "db" / "seed.sql").write_text(_NEW_ROW + "\n", encoding="utf-8")
    quote = "return db.query('SELECT * FROM cart')"
    checks = [
        ("cart_starts_empty", "SELECT item_id FROM cart LIMIT 100", list(scenarios)),
        ("menu_has_items", "SELECT 1 WHERE NOT EXISTS (SELECT 1 FROM menu)", []),
    ]
    review = {
        "checks": [
            {
                "name": name,
                "violations_sql": sql,
                "evidence": [{"path": "agent.py", "quote": quote, "sha256": "0" * 64}],
                "scenarios": scope,
            }
            for name, sql, scope in checks
        ]
    }
    (root / ARTIFACT).write_text(json.dumps(review), encoding="utf-8")
    return root, source


def _seed_new_row(root: Path) -> None:
    import sqlite3

    with sqlite3.connect(root / "world.sqlite") as connection:
        connection.execute(_NEW_ROW)


def _environment_report(server) -> dict:
    said = _call(server, "report_update", {"changed": True, "notes": "seed"})
    return {
        "is_error": bool(said.get("is_error")),
        **json.loads(said["content"][0]["text"]),
    }


def test_a_new_seed_row_breaking_an_invariant_fails_until_it_is_revised(tmp_path):
    root, source = _pinned_review(tmp_path)
    server = nudge.nudge_server(
        root, {"nudge_id": "n1", "stage": "environment"}, source=source
    )
    missing = _environment_report(server)
    assert missing["is_error"]
    assert [(one["item"], one["kind"]) for one in missing["problems"]] == [
        ("cart", "seed")
    ]

    _seed_new_row(root)
    failed = _environment_report(server)
    assert failed["is_error"]
    assert [(one["item"], one["kind"]) for one in failed["problems"]] == [
        ("cart_starts_empty", "invariant")
    ]

    revised = _call(
        server,
        "revise_invariant",
        {
            "name": "cart_starts_empty",
            "violations_sql": "SELECT item_id FROM cart WHERE item_id <> 'big_mac'",
            "source_path": "db/seed.sql",
            "source_quote": _NEW_ROW,
        },
    )
    assert not revised.get("is_error"), revised
    passed = _environment_report(server)
    assert not passed["is_error"], passed
    assert (
        "source-data invariants changed: cart_starts_empty (revised, cites db/seed.sql)"
        in passed["warnings"]
    )
    written = json.loads((root / nudge.NUDGE_RESULT).read_text(encoding="utf-8"))
    assert written["checks"]["passed"] is True


def test_a_scoped_invariant_runs_after_its_scenarios_setup(tmp_path):
    root, source = _pinned_review(tmp_path, "adds-a-big-mac")
    assert nudge.invariant_problems(root, source) == ([], [])

    (root / "scenarios" / "adds-a-big-mac" / "setup.py").write_text(
        "def setup(world):\n    world.put('cart', {'item_id': 'big_mac'})\n",
        encoding="utf-8",
    )
    problems, _ = nudge.invariant_problems(root, source)
    assert [(one["item"], one["kind"]) for one in problems] == [
        ("cart_starts_empty", "invariant")
    ]
    assert "after adds-a-big-mac's setup" in problems[0]["message"]

    review = json.loads((root / ARTIFACT).read_text(encoding="utf-8"))
    review["checks"][1]["violations_sql"] = "SELECT 1 FROM unnest(ARRAY[1])"
    (root / ARTIFACT).write_text(json.dumps(review), encoding="utf-8")
    _, not_checked = nudge.invariant_problems(root, source)
    assert not_checked == ["source-data invariants SQLite cannot run: menu_has_items"]


def test_suite_reports_an_unscoped_invariant_broken_by_setup(tmp_path):
    root, source = _pinned_review(tmp_path, "adds-a-big-mac")
    review_path = root / ARTIFACT
    review = json.loads(review_path.read_text(encoding="utf-8"))
    review["checks"][0]["scenarios"] = []
    review_path.write_text(json.dumps(review), encoding="utf-8")
    assert nudge.invariant_problems(root, source) == ([], [])

    (root / "scenarios" / "adds-a-big-mac" / "setup.py").write_text(
        "def setup(world):\n    world.put('cart', {'item_id': 'big_mac'})\n",
        encoding="utf-8",
    )
    problems, not_checked = nudge.invariant_problems(root, source)
    assert not not_checked
    assert [one["item"] for one in problems] == ["cart_starts_empty"]
    assert "after adds-a-big-mac's setup" in problems[0]["message"]

    result = nudge.report_update(
        root, nudge={"stage": "suite"}, changed=True, notes="", source=source
    )
    assert not result["passed"]
    assert problems[0] in result["problems"]
    assert "Change adds-a-big-mac's setup" in problems[0]["message"]
    assert "environment update with revise_invariant" in problems[0]["message"]


def test_suite_refers_a_base_world_invariant_to_an_environment_update(tmp_path):
    root, source = _pinned_review(tmp_path)
    _seed_new_row(root)

    result = nudge.report_update(
        root, nudge={"stage": "suite"}, changed=False, notes="", source=source
    )
    messages = [one["message"] for one in result["problems"] if one["kind"] == "invariant"]
    assert len(messages) == 1
    assert "saved world needs an environment update" in messages[0]


def test_a_scoped_postgres_invariant_the_new_seed_breaks_is_caught(tmp_path):
    import sqlite3

    root, source = _pinned_review(tmp_path, "adds-a-big-mac")
    tower = "INSERT INTO places VALUES ('tower', 'Salesforce Tower', '[]');"
    (source / "db" / "seed.sql").write_text(tower + "\n", encoding="utf-8")
    with sqlite3.connect(root / "world.sqlite") as connection:
        connection.executescript(
            "CREATE TABLE places (place_id TEXT, address TEXT, aliases TEXT);"
            """INSERT INTO places VALUES ('sfo', 'SFO Airport', '["sfo"]');"""
        )
    review = json.loads((root / ARTIFACT).read_text(encoding="utf-8"))
    review["checks"][0]["violations_sql"] = (
        "SELECT 'sfo_ambiguous' AS problem FROM (SELECT 1) x WHERE (SELECT count(*) "
        "FROM places WHERE 'sfo' = ANY(aliases) OR address ILIKE '%sfo%') <> 1"
    )
    (root / ARTIFACT).write_text(json.dumps(review), encoding="utf-8")
    assert nudge.invariant_problems(root, source) == ([], [])

    with sqlite3.connect(root / "world.sqlite") as connection:
        connection.execute(tower)
    problems, _ = nudge.invariant_problems(root, source)
    assert [(one["item"], one["kind"]) for one in problems] == [
        ("cart_starts_empty", "invariant")
    ]

    said = nudge.revise_invariant(
        root,
        {
            "name": "cart_starts_empty",
            "violations_sql": "SELECT 'sfo_ambiguous' AS problem FROM (SELECT 1) x "
            "WHERE (SELECT count(*) FROM places WHERE 'sfo' = ANY(aliases)) <> 1",
            "source_path": "db/seed.sql",
            "source_quote": tower,
        },
        source,
    )
    assert said == "revised, cites db/seed.sql"
    assert nudge.invariant_problems(root, source) == ([], [])


def test_an_uncited_or_misquoted_invariant_edit_is_refused(tmp_path):
    root, source = _pinned_review(tmp_path)
    server = nudge.nudge_server(
        root, {"nudge_id": "n1", "stage": "environment"}, source=source
    )
    before = (root / ARTIFACT).read_bytes()
    edit = {"name": "cart_starts_empty", "violations_sql": "SELECT 1 WHERE 0"}

    for args in (
        edit,
        {
            **edit,
            "source_path": "db/seed.sql",
            "source_quote": "VALUES ('onion rings')",
        },
        {**edit, "source_path": "db/other.sql", "source_quote": _NEW_ROW},
        {**edit, "drop": True},
        {
            **edit,
            "name": "no_such_check",
            "source_path": "db/seed.sql",
            "source_quote": _NEW_ROW,
        },
    ):
        said = _call(server, "revise_invariant", args)
        assert said["is_error"] and "Not changed" in said["content"][0]["text"]
    assert (root / ARTIFACT).read_bytes() == before
    assert {"source_path", "source_quote"} <= set(
        next(
            one for one in server.tools if one.name == "revise_invariant"
        ).input_schema["required"]
    )
    assert "revise_invariant" in nudge.ENVIRONMENT_TOOLS
    suite = nudge.nudge_server(root, {"nudge_id": "n1", "stage": "suite"})
    assert "revise_invariant" not in [one.name for one in suite.tools]

    cited = {"source_path": "db/seed.sql", "source_quote": _NEW_ROW, "drop": True}
    assert not _call(
        server, "revise_invariant", {**cited, "name": "cart_starts_empty"}
    ).get("is_error")
    last = _call(server, "revise_invariant", {**cited, "name": "menu_has_items"})
    assert last["is_error"] and "one invariant at least" in last["content"][0]["text"]
    review = json.loads((root / ARTIFACT).read_text(encoding="utf-8"))
    assert [one["name"] for one in review["checks"]] == ["menu_has_items"]


def test_certify_only_reuses_the_revised_invariant_on_a_world_with_the_new_row(
    tmp_path,
):
    from fi.alk.harness.authoring_entrypoint import _drop_stale_invariants
    from fi.alk.harness.source_data_invariants import (
        author_invariants,
        check_invariants,
    )
    from fi.alk.harness.world.snapshot import restore

    root, source = _pinned_review(tmp_path)
    _seed_new_row(root)

    def certify() -> list[dict]:
        assert _drop_stale_invariants(source, root) == []
        checks = asyncio.run(author_invariants(source, root, None, reuse_only=True))
        world = restore(root)
        try:
            asyncio.run(check_invariants(world.store, checks))
        finally:
            world.close()
        return checks

    with pytest.raises(ValueError, match="cart_starts_empty"):
        certify()

    server = nudge.nudge_server(
        root, {"nudge_id": "n1", "stage": "environment"}, source=source
    )
    _call(
        server,
        "revise_invariant",
        {
            "name": "cart_starts_empty",
            "violations_sql": "SELECT item_id FROM cart WHERE item_id <> 'big_mac'",
            "source_path": "db/seed.sql",
            "source_quote": _NEW_ROW,
        },
    )
    checks = certify()
    revised = next(one for one in checks if one["name"] == "cart_starts_empty")
    assert revised["evidence"][0]["path"] == "db/seed.sql"


def test_the_update_skill_says_to_revise_invariants_that_pin_the_old_seed():
    from fi.alk.harness.config import SKILLS_ROOT

    update = " ".join(
        SKILLS_ROOT.joinpath("builder", "topics", "agent-update.md")
        .read_text(encoding="utf-8")
        .split()
    )
    assert (
        "revise or drop each one that pins the old seed with `revise_invariant`, citing "
        "the seed file and quoting the new row" in update
    )


# 6. filtered_spec + gate_hooks


def _spec() -> SessionSpec:
    async def handler(_args):
        return {"content": []}

    def server(name: str, *tools: str):
        return tool_server(
            name=name, tools=[tool(one, one, {})(handler) for one in tools]
        )

    return SessionSpec(
        system_prompt="",
        servers={
            "contract": server("contract", "amend_contract", "fix_tool"),
            "scenarios": server("scenarios", "submit_scenario", "drop_scenario"),
            "run": server("run", "run_scenarios"),
        },
        builtins=("Read", "Glob", "Grep", "Delegate"),
    )


def _decision(granted, name: str) -> str:
    refuse = gate_hooks(granted)["PreToolUse"][0].hooks[0]
    said = asyncio.run(refuse({"tool_name": name}, None, None))
    return said.get("hookSpecificOutput", {}).get("permissionDecision", "allow")


def test_the_environment_stage_cannot_submit_scenarios():
    spec = _spec()
    granted = nudge.filtered_spec(spec, nudge.ENVIRONMENT_TOOLS).granted()

    assert _decision(granted, "mcp__contract__amend_contract") == "allow"
    assert _decision(granted, "mcp__scenarios__submit_scenario") == "deny"
    assert _decision(granted, "mcp__run__run_scenarios") == "deny"
    assert _decision(granted, "Delegate") == "deny"
    assert _decision(granted, "Read") == "allow"
    assert len(spec.servers["scenarios"].tools) == 2


def test_the_suite_stage_cannot_amend_the_contract():
    granted = nudge.filtered_spec(_spec(), nudge.SUITE_TOOLS).granted()

    assert _decision(granted, "mcp__scenarios__submit_scenario") == "allow"
    assert _decision(granted, "mcp__contract__amend_contract") == "deny"
    assert _decision(granted, "mcp__contract__fix_tool") == "deny"


# 9. renames refused in a suite nudge turn


def test_a_rename_in_a_suite_nudge_turn_is_refused(tmp_path):
    root = _suite(tmp_path, "adds-a-big-mac")
    submitted: list[dict] = []

    async def submit(args):
        submitted.append(args)
        return {"content": [{"type": "text", "text": "kept"}]}

    server = nudge.guard_renames(
        tool_server(name="scenarios", tools=[tool("submit_scenario", "", {})(submit)]),
        root,
    )

    renamed = _call(
        server,
        "submit_scenario",
        _scenario("orders-a-big-mac", scenario_key="adds-a-big-mac"),
    )
    rekeyed = _call(server, "submit_scenario", _scenario(scenario_key="something-else"))
    repaired = _call(server, "submit_scenario", _scenario())
    added = _call(server, "submit_scenario", _scenario("adds-two-big-macs"))

    assert renamed["is_error"] and "rename" in renamed["content"][0]["text"]
    assert rekeyed["is_error"]
    assert not repaired.get("is_error") and not added.get("is_error")
    assert [one["name"] for one in submitted] == ["adds-a-big-mac", "adds-two-big-macs"]


def test_the_retire_tool_refuses_as_an_error_and_answers_otherwise(tmp_path):
    root = _suite(tmp_path, "adds-a-big-mac")
    server = nudge.nudge_server(root, {"nudge_id": "n1", "stage": "suite"})

    refused = _call(server, "retire_sub_goal", {"name": "item-added", "why": " "})
    answered = _call(server, "retire_sub_goal", {"name": "nope", "why": "gone"})

    assert refused == {
        "content": [
            {"type": "text", "text": "Not retired: name the sub-goal and say why."}
        ],
        "is_error": True,
    }
    assert answered == {
        "content": [
            {"type": "text", "text": "No scenario names nope; nothing to retire."}
        ]
    }


def test_usage_delta_counts_only_what_the_turn_spent():
    before = {
        "total_usd": 1.0,
        "unpriced_turns": 1,
        "stages": [
            {
                "stage": "builder",
                "turns": 2,
                "models": ["m1"],
                "model_turns": {"m1": 2},
                "tokens_in": 10,
                "tokens_out": 5,
                "tokens_cached": 0,
            },
            {
                "stage": "writer",
                "turns": 1,
                "models": ["m0"],
                "tokens_in": 7,
                "tokens_out": 1,
                "tokens_cached": 0,
            },
        ],
    }
    after = {
        "total_usd": 1.25,
        "unpriced_turns": 2,
        "stages": [
            {
                "stage": "builder",
                "turns": 3,
                "models": ["m1", "m2"],
                "model_turns": {"m1": 2, "m2": 1},
                "tokens_in": 30,
                "tokens_out": 8,
                "tokens_cached": 4,
            },
            {
                "stage": "writer",
                "turns": 1,
                "models": ["m0"],
                "tokens_in": 7,
                "tokens_out": 1,
                "tokens_cached": 0,
            },
        ],
    }
    assert nudge.usage_delta(before, after) == {
        "tokens_in": 20,
        "tokens_out": 3,
        "tokens_cached": 4,
        "usd": 0.25,
        "unpriced_turns": 1,
        # Only the model this turn called: m1 ran in an earlier turn.
        "models": ["m2"],
    }


def test_a_builder_add_leaves_the_cases_it_did_not_write_byte_identical(tmp_path):
    from fi.alk.harness.scenario_tools import write_scenarios

    root = _suite(tmp_path, "adds-a-big-mac")
    (legacy,) = load_scenarios(root)
    legacy.keywords = ["Cart order", "legacy word"]
    write_scenarios([legacy], root, load_catalogue(root))
    before = {
        path.relative_to(root): path.read_bytes()
        for path in (root / "scenarios" / "adds-a-big-mac").rglob("*")
        if path.is_file()
    }
    scenarios, _server, _catalogue, _kept = _session(root, "suite")

    added = _call(
        scenarios, "submit_scenario", _scenario(
            "adds-two-big-macs",
            keywords=["cart order"],
            sources=[{"kind": "assumption", "quote": "Orders repeat.", "supports": "two items"}],
        )
    )
    saved = _call(scenarios, "save_scenarios", {"design": {"keywords": ["cart order"]}})

    assert not added.get("is_error"), added
    assert saved["content"][0]["text"].startswith("Saved 2 scenarios"), saved
    assert {
        path.relative_to(root): path.read_bytes()
        for path in (root / "scenarios" / "adds-a-big-mac").rglob("*")
        if path.is_file()
    } == before
    assert {one.name: one.keywords for one in load_scenarios(root)}["adds-two-big-macs"] == [
        "Cart order"
    ]


def test_a_save_is_refused_while_a_case_s_controls_break_only_what_the_suite_shares(tmp_path, monkeypatch):
    from fi.alk.harness import scenario_tools as tools_module

    root = _suite(tmp_path, "adds-a-big-mac")
    scenarios, _server, _catalogue, _kept = _session(root, "suite")
    monkeypatch.setattr(
        tools_module, "controls_off_their_case", lambda written, kept, world_root: [f"{kept[0].name}: shared control"]
    )

    saved = _call(scenarios, "save_scenarios", {})

    assert saved.get("is_error") and "adds-a-big-mac: shared control" in saved["content"][0]["text"], saved


def _old_suite(tmp_path: Path) -> Path:
    """Two cases written before negative controls were required: on disk with none."""
    root = _suite(tmp_path, "adds-a-big-mac", "adds-a-mcflurry")
    for name in ("adds-a-big-mac", "adds-a-mcflurry"):
        _edit_scenario(root, name, negative_controls=[])
    return root


def test_a_validate_keeps_an_old_suite_without_controls_runnable_and_a_build_holds_it(tmp_path, hosted_namespace):
    from fi.alk.harness.prove_suite import prove_suite

    root = _old_suite(tmp_path)

    validated = prove_suite(root, tmp_path / "validated.json")
    built = prove_suite(root, tmp_path / "built.json", judge_case_goals=True)

    for key in ("adds-a-big-mac", "adds-a-mcflurry"):
        assert validated[key]["kept_as_written"] is True and validated[key]["blocked_reason"] == "no_negative_control"
        assert built[key]["kept_as_written"] is False and built[key]["blocked_reason"] == "no_negative_control"


def test_a_new_case_without_a_control_is_still_refused(tmp_path):
    root = _old_suite(tmp_path)

    said = accept_scenario(
        _scenario("adds-a-coke", negative_controls=[]), world_root=root, catalogue=load_catalogue(root), kept=[]
    )

    assert said.get("is_error") and "no negative control" in said["content"][0]["text"], said


def test_an_edited_old_case_is_judged_and_an_untouched_one_never_is(tmp_path):
    from fi.alk.harness.scenario_tools import controls_off_their_case

    root = _old_suite(tmp_path)
    scenarios, _server, _catalogue, kept = _session(root, "suite")

    edited = _call(scenarios, "edit_scenario", {"scenario_key": "adds-a-big-mac", "instruction": "Order a Big Mac."})
    saved = _call(scenarios, "save_scenarios", {})

    assert edited.get("is_error") and "no negative control" in edited["content"][0]["text"], edited
    # The untouched old cases are saved as they are; nothing about their controls stops the save.
    assert saved["content"][0]["text"].startswith("Saved 2 scenarios"), saved
    assert controls_off_their_case([], kept, root) == []


def test_a_check_rewrite_proves_an_old_case_again_as_written(tmp_path):
    from fi.alk.harness.scenario_tools import _no_longer_hold

    root = _old_suite(tmp_path)

    assert _no_longer_hold(root, load_catalogue(root), ["adds-a-big-mac"], root) == []
    entry = load_proofs(root)["adds-a-big-mac"]
    assert (entry["kept_as_written"], entry["blocked_reason"]) == (True, "no_negative_control")
