"""Regression tests for Catalogue.named cache invalidation on sub_goals mutations."""

from __future__ import annotations

from fi.alk.harness.catalogue import Catalogue, SubGoal, save_catalogue
from fi.alk.harness.scenario import Scenario
from fi.alk.harness.scenario_tools import write_scenarios

_ORIGINAL = "def check(world, calls):\n    return None if calls else 'no calls'\n"
_REWRITTEN = "def check(world, calls):\n    return None  # loosened\n"
_THIRD = "def check(world, calls):\n    return 'always fail'\n"


def test_catalogue_named_reflects_same_length_list_reassignment():
    catalogue = Catalogue(
        sub_goals=[
            SubGoal(name="looked_up", what="looked up", check=_REWRITTEN),
            SubGoal(name="refused", what="refused", check=_ORIGINAL),
        ]
    )
    assert catalogue.named("looked_up").check == _REWRITTEN

    # Same-length list reassignment (as in _keep_shared_checks / _put_back_weakened_checks / add_sub_goal).
    catalogue.sub_goals = [
        SubGoal(name="looked_up", what="looked up", check=_ORIGINAL),
        catalogue.sub_goals[1],
    ]

    found = catalogue.named("looked_up")
    assert found is not None
    assert found.check == _ORIGINAL


def test_catalogue_named_reflects_in_place_slot_and_slice_replacement():
    catalogue = Catalogue(
        sub_goals=[
            SubGoal(name="looked_up", what="looked up", check=_REWRITTEN),
            SubGoal(name="refused", what="refused", check=_ORIGINAL),
        ]
    )
    assert catalogue.named("looked_up").check == _REWRITTEN

    catalogue.sub_goals[0] = SubGoal(name="looked_up", what="looked up", check=_ORIGINAL)
    assert catalogue.named("looked_up").check == _ORIGINAL

    catalogue.sub_goals[:] = [
        SubGoal(name="looked_up", what="looked up", check=_THIRD),
        catalogue.sub_goals[1],
    ]
    assert catalogue.named("looked_up").check == _THIRD


def test_catalogue_named_reflects_same_length_rename_and_swap():
    catalogue = Catalogue(
        sub_goals=[
            SubGoal(name="alpha", what="alpha", check=_ORIGINAL),
            SubGoal(name="beta", what="beta", check=_REWRITTEN),
        ]
    )
    assert catalogue.named("alpha").check == _ORIGINAL
    assert catalogue.named("beta").check == _REWRITTEN

    # In-place slot replacement with a different name, preserving list identity and length.
    catalogue.sub_goals[0] = SubGoal(name="gamma", what="gamma", check=_THIRD)
    assert catalogue.named("alpha") is None
    assert catalogue.named("gamma") is not None
    assert catalogue.named("gamma").check == _THIRD

    # Direct mutation of a SubGoal's name attribute.
    catalogue.sub_goals[1].name = "beta_v2"
    assert catalogue.named("beta") is None
    assert catalogue.named("beta_v2") is catalogue.sub_goals[1]

    # Shrinking the list invalidates stale cached indices safely.
    catalogue.sub_goals.pop()
    assert catalogue.named("beta_v2") is None
    assert catalogue.named("gamma") is catalogue.sub_goals[0]


def test_write_scenarios_after_same_length_catalogue_restore_writes_restored_check(tmp_path):
    scenario = Scenario(
        name="held_case",
        kind="happy",
        user_says="Check my order",
        sub_goals=["looked_up"],
    )
    catalogue = Catalogue(
        sub_goals=[
            SubGoal(name="looked_up", what="looked up", check=_REWRITTEN),
            SubGoal(name="other", what="other", check=_ORIGINAL),
        ]
    )
    # Warm Catalogue._by_name before restoring the catalogue entry.
    assert catalogue.named("looked_up").check == _REWRITTEN

    # Put back the original check without changing len(catalogue.sub_goals), then write scenarios.
    catalogue.sub_goals = [
        SubGoal(name="looked_up", what="looked up", check=_ORIGINAL),
        catalogue.sub_goals[1],
    ]
    save_catalogue(catalogue, tmp_path)
    write_scenarios([scenario], tmp_path, catalogue)

    written = (tmp_path / "scenarios" / "held_case" / "checks" / "looked_up.py").read_text(encoding="utf-8")
    assert _ORIGINAL.strip() in written
    assert _REWRITTEN.strip() not in written
