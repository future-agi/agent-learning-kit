"""Offline coverage of platform eval names and template reuse."""

import re
from unittest.mock import Mock

import pytest

from fi.alk.harness.run import platform_evals
from fi.evals.manager_types import TemplateDetailResponse, TemplateListItem, TemplateListResponse


@pytest.mark.parametrize("name_for", [platform_evals.eval_name, platform_evals.suite_eval_name])
def test_platform_eval_names_are_valid_and_stable(name_for):
    for agent, goal in [
        ("a" * 63, "tail"),
        ("helper", "b" * 56 + "_ending"),
        ("_helper", "_first-_second_-third_"),
        ("helper", "first-_second_-third"),
        ("---", "___"),
    ]:
        name = name_for(agent, goal)
        assert re.fullmatch(r"[a-z0-9_-]{1,64}", name)
        assert name == name.strip("-_")
        assert "_-" not in name and "-_" not in name
        assert name == name_for(agent, goal)

    assert name_for("a" * 63, "first") != name_for("a" * 63, "second")


@pytest.mark.parametrize("matches", [True, False], ids=["unchanged", "changed"])
def test_ensure_updates_only_changed_instructions(monkeypatch, matches):
    name = "helper-explains"
    claim, agent, rules = "explained the decision", "helper", ["give a reason"]
    wanted = platform_evals.instructions_for(claim, agent, rules)
    manager = Mock()
    manager.list_templates.return_value = TemplateListResponse(
        items=[TemplateListItem(id="t", name=name)]
    )
    manager.get_template.return_value = TemplateDetailResponse(
        id="t", name=name, instructions=wanted if matches else "old instructions", model="custom"
    )
    monkeypatch.setattr(platform_evals, "_client_kwargs", lambda: {})
    monkeypatch.setattr("fi.evals.EvalTemplateManager", lambda **_: manager)

    assert platform_evals.ensure(name, claim, agent, rules)
    manager.get_template.assert_called_once_with("t")
    manager.create_template.assert_not_called()
    if matches:
        manager.update_template.assert_not_called()
    else:
        manager.update_template.assert_called_once_with("t", instructions=wanted)
