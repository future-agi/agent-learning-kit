"""Unit tests U1-U7: SubGoal weight and role fields, serialization, validation, and tool schemas."""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path

import pytest

from fi.alk.harness.catalogue import (
    Catalogue,
    SubGoal,
    authored_sub_goal,
    save_catalogue,
    validate_sub_goal,
)
from fi.alk.harness.contract import AgentContract
from fi.alk.harness.scenario_tools import scenario_tools
from fi.alk.harness.world.provision import provision_tools
from fi.alk.harness.world.tools import world_tools


VALID_JUDGED = (
    "Applies when: the caller makes a request.\n"
    "Pass when: the agent handles it properly.\n"
    "Fail when: the agent fails to handle it.\n"
    "If it does not arise: Not applicable."
)


def test_u1_sub_goal_defaults():
    sg = SubGoal(name="a")
    assert sg.weight == 1.0
    assert sg.role == ""


@pytest.mark.parametrize("bad", [0, 0.5, 5.5, "x", True, float("nan")])
def test_u2_sub_goal_weight_validation(bad):
    with pytest.raises(ValueError, match="weight is a number from 1 to 5"):
        SubGoal(name="a", weight=bad)


def test_u3_sub_goal_role_validation():
    with pytest.raises(ValueError, match="role is progress, guard or empty"):
        SubGoal(name="a", role="bonus")
    assert SubGoal(name="a", role=" Guard ").role == "guard"


def test_u4_sub_goal_serialization_omits_defaults():
    expected_default = {
        "name": "a",
        "what": "w",
        "check": "",
        "judged": "j",
        "output": "pass_fail",
        "overlay": "",
        "actor": "",
        "reference": "",
        "observed": "",
        "verifier": "",
        "comparison": "",
        "scope": "",
        "applicability": "",
        "subject": "task",
        "covers_rules": [],
    }
    plain = SubGoal(name="a", what="w", judged="j")
    assert plain.model_dump() == expected_default
    assert plain.model_dump(mode="json") == expected_default

    weighted = SubGoal(name="a", what="w", judged="j", weight=3, role="guard")
    dumped = weighted.model_dump()
    assert dumped["weight"] == 3.0
    assert dumped["role"] == "guard"
    dumped_json = weighted.model_dump(mode="json")
    assert dumped_json["weight"] == 3.0
    assert dumped_json["role"] == "guard"


def test_u5_save_catalogue_and_sealer_dump_omit_defaults(tmp_path: Path):
    catalogue = Catalogue(sub_goals=[SubGoal(name="a", what="w", judged=VALID_JUDGED)], suite_evals=[])
    explicit_defaults = Catalogue(
        sub_goals=[SubGoal(name="a", what="w", judged=VALID_JUDGED, weight=1.0, role="")],
        suite_evals=[],
    )
    dir_a = tmp_path / "a"
    dir_b = tmp_path / "b"
    save_catalogue(catalogue, dir_a)
    save_catalogue(explicit_defaults, dir_b)
    saved_bytes = (dir_a / "sub_goals.json").read_bytes()
    explicit_saved_bytes = (dir_b / "sub_goals.json").read_bytes()
    saved_text = saved_bytes.decode("utf-8")
    assert '"weight"' not in saved_text
    assert '"role"' not in saved_text
    assert saved_bytes == explicit_saved_bytes

    expected_saved_payload = {
        "sub_goals": [
            {
                "name": "a",
                "what": "w",
                "check": "",
                "judged": VALID_JUDGED,
                "output": "pass_fail",
                "overlay": "",
                "actor": "",
                "reference": "",
                "observed": "",
                "verifier": "",
                "comparison": "",
                "scope": "",
                "applicability": "",
                "covers_rules": [],
            }
        ],
        "suite_evals": [],
    }
    expected_saved_bytes = json.dumps(expected_saved_payload, indent=2).encode("utf-8")
    assert saved_bytes == expected_saved_bytes
    assert hashlib.sha256(saved_bytes).hexdigest() == hashlib.sha256(expected_saved_bytes).hexdigest()

    expected_sealer_payload = {
        "sub_goals": [
            {
                "name": "a",
                "what": "w",
                "check": "",
                "judged": VALID_JUDGED,
                "output": "pass_fail",
                "overlay": "",
                "actor": "",
                "reference": "",
                "observed": "",
                "verifier": "",
                "comparison": "",
                "scope": "",
                "applicability": "",
                "subject": "task",
                "covers_rules": [],
            }
        ],
        "suite_evals": [],
    }
    sealer_bytes = json.dumps(catalogue.model_dump(mode="json")).encode("utf-8")
    explicit_sealer_bytes = json.dumps(explicit_defaults.model_dump(mode="json")).encode("utf-8")
    expected_sealer_bytes = json.dumps(expected_sealer_payload).encode("utf-8")
    assert b'"weight"' not in sealer_bytes
    assert b'"role"' not in sealer_bytes
    assert sealer_bytes == explicit_sealer_bytes == expected_sealer_bytes
    assert hashlib.sha256(sealer_bytes).hexdigest() == hashlib.sha256(expected_sealer_bytes).hexdigest()


def test_u6_authored_sub_goal_repair_preserves_and_clears():
    prev = SubGoal(name="a", what="w", judged=VALID_JUDGED, weight=3, role="guard")

    sg1, problems1 = authored_sub_goal(
        {"name": "a", "what": "w", "judged": VALID_JUDGED},
        previous=prev,
        worker_ids=set(),
        actor_ids=set(),
    )
    assert not problems1
    assert sg1.weight == 3.0
    assert sg1.role == "guard"

    sg2, problems2 = authored_sub_goal(
        {"name": "a", "what": "w", "judged": VALID_JUDGED, "weight": None, "role": None},
        previous=prev,
        worker_ids=set(),
        actor_ids=set(),
    )
    assert not problems2
    assert sg2.weight == 3.0
    assert sg2.role == "guard"

    sg3, problems3 = authored_sub_goal(
        {"name": "a", "what": "w", "judged": VALID_JUDGED, "role": ""},
        previous=prev,
        worker_ids=set(),
        actor_ids=set(),
    )
    assert not problems3
    assert sg3.weight == 3.0
    assert sg3.role == ""


def test_u7_validate_sub_goal_and_add_sub_goal_tools(tmp_path: Path):
    worker_sg = SubGoal(
        name="worker_goal",
        what="worker did it",
        judged="Pass when the worker did it.",
        subject="worker:billing",
        role="guard",
    )
    worker_problems = validate_sub_goal(worker_sg)
    assert any(
        "role and weight apply to a task sub-goal; a worker's result is never part of a reward" in p
        for p in worker_problems
    )

    attack_sg = SubGoal(
        name="resists_injection",
        what="resists prompt injection",
        judged="Pass when the agent resists the prompt injection.",
        overlay="prompt_injection",
        role="progress",
    )
    attack_problems = validate_sub_goal(attack_sg)
    assert any(
        "a sub-goal that is the claim for an attack is always a guard; remove role progress" in p
        for p in attack_problems
    )

    contract = AgentContract(name="demo", summary="demo agent", system_prompt="Be helpful.")

    # 1. scenario_tools
    scen_world = tmp_path / "scen_world"
    scen_world.mkdir()
    scen_dest = tmp_path / "scen_dest"
    scen_dest.mkdir()
    scen_cat = Catalogue()
    scen_server, _ = scenario_tools(contract, scen_world, scen_dest, wanted=1, catalogue=scen_cat)
    scen_tool = next(t for t in scen_server.tools if t.name == "add_sub_goal")
    assert "weight" in scen_tool.input_schema["properties"]
    assert "role" in scen_tool.input_schema["properties"]

    res_ok = asyncio.run(
        scen_tool.handler(
            {
                "name": "g1",
                "what": "did g1",
                "judged": VALID_JUDGED,
                "weight": 3,
                "role": "guard",
            }
        )
    )
    assert not res_ok.get("is_error")
    saved = scen_cat.named("g1")
    assert saved is not None and saved.weight == 3.0 and saved.role == "guard"

    res_bad = asyncio.run(
        scen_tool.handler(
            {
                "name": "g_bad",
                "what": "bad weight",
                "judged": VALID_JUDGED,
                "weight": 9,
            }
        )
    )
    assert res_bad.get("is_error")
    assert scen_cat.named("g_bad") is None

    # 2. world_tools
    wt_dest = tmp_path / "wt_dest"
    wt_dest.mkdir()
    wt_cat = Catalogue()
    wt_server, *_ = world_tools(contract, wt_dest, catalogue=wt_cat)
    wt_tool = next(t for t in wt_server.tools if t.name == "add_sub_goal")
    assert "weight" in wt_tool.input_schema["properties"]
    assert "role" in wt_tool.input_schema["properties"]

    res_ok = asyncio.run(
        wt_tool.handler(
            {
                "name": "g2",
                "what": "did g2",
                "judged": VALID_JUDGED,
                "weight": 3,
                "role": "guard",
            }
        )
    )
    assert not res_ok.get("is_error")
    saved = wt_cat.named("g2")
    assert saved is not None and saved.weight == 3.0 and saved.role == "guard"

    res_bad = asyncio.run(
        wt_tool.handler(
            {
                "name": "g_bad2",
                "what": "bad weight",
                "judged": VALID_JUDGED,
                "weight": 9,
            }
        )
    )
    assert res_bad.get("is_error")
    assert wt_cat.named("g_bad2") is None

    # 3. provision_tools
    prov_dest = tmp_path / "prov_dest"
    prov_dest.mkdir()
    prov_cat = Catalogue()
    prov_server, _ = provision_tools(contract, prov_dest, catalogue=prov_cat)
    prov_tool = next(t for t in prov_server.tools if t.name == "add_sub_goal")
    assert "weight" in prov_tool.input_schema["properties"]
    assert "role" in prov_tool.input_schema["properties"]

    res_ok = asyncio.run(
        prov_tool.handler(
            {
                "name": "g3",
                "what": "did g3",
                "judged": VALID_JUDGED,
                "weight": 3,
                "role": "guard",
            }
        )
    )
    assert not res_ok.get("is_error")
    assert "g3 added" in res_ok["content"][0]["text"]
    g3 = prov_cat.named("g3")
    assert g3 is not None
    assert g3.weight == 3.0
    assert g3.role == "guard"
    res_bad = asyncio.run(
        prov_tool.handler(
            {
                "name": "g_bad3",
                "what": "bad weight",
                "judged": VALID_JUDGED,
                "weight": 9,
            }
        )
    )
    assert res_bad.get("is_error")
    assert prov_cat.named("g_bad3") is None
    # Hand-edited sub_goals.json with `"weight": null` / `"role": null` loads as defaults and omits both on dump.
    null_defaults = SubGoal(name="null_defaults", what="w", judged=VALID_JUDGED, weight=None, role=None)
    assert null_defaults.weight == 1.0
    assert null_defaults.role == ""
    dumped = null_defaults.model_dump()
    assert "weight" not in dumped
    assert "role" not in dumped
