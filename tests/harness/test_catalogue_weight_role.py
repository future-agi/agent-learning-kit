"""Unit tests U1-U7: SubGoal weight and role fields, serialization, validation, and tool schemas."""

from __future__ import annotations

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

    # Valid task sub-goal with explicit weight and role passes validate_sub_goal.
    valid_sg = SubGoal(
        name="refund_verified",
        what="refund verified",
        judged=VALID_JUDGED,
        weight=3,
        role="guard",
    )
    assert validate_sub_goal(valid_sg) == []

    # Hand-edited sub_goals.json with `"weight": null` / `"role": null` loads as defaults and omits both on dump.
    null_defaults = SubGoal(name="null_defaults", what="w", judged=VALID_JUDGED, weight=None, role=None)
    assert null_defaults.weight == 1.0
    assert null_defaults.role == ""
    dumped = null_defaults.model_dump()
    assert "weight" not in dumped
    assert "role" not in dumped


def test_builder_add_sub_goal_schemas_omit_weight_and_role(tmp_path: Path):
    """Builder MCP add_sub_goal schemas must not expose weight or role so standard builds stay unchanged."""
    contract = AgentContract(name="demo", summary="demo agent", system_prompt="Be helpful.")

    scen_world = tmp_path / "scen_world"
    scen_world.mkdir()
    scen_dest = tmp_path / "scen_dest"
    scen_dest.mkdir()
    scen_server, _ = scenario_tools(contract, scen_world, scen_dest, wanted=1, catalogue=Catalogue())

    wt_dest = tmp_path / "wt_dest"
    wt_dest.mkdir()
    wt_server, *_ = world_tools(contract, wt_dest, catalogue=Catalogue())

    prov_dest = tmp_path / "prov_dest"
    prov_dest.mkdir()
    prov_server, _ = provision_tools(contract, prov_dest)

    for label, server in (
        ("scenario_tools", scen_server),
        ("world_tools", wt_server),
        ("provision_tools", prov_server),
    ):
        tool = next(t for t in server.tools if t.name == "add_sub_goal")
        props = tool.input_schema["properties"]
        assert "weight" not in props, f"{label} unexpectedly exposes weight"
        assert "role" not in props, f"{label} unexpectedly exposes role"
        desc = tool.description.lower()
        assert "weight" not in desc, f"{label} description mentions weight"
        assert "role" not in desc, f"{label} description mentions role"
