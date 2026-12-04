"""The retail-returns pilot can field a real customer: a scenario and the prompt the environment ships."""

from __future__ import annotations

from pathlib import Path

import pytest

from fi.alk.harness.contract import AgentContract
from fi.alk.harness.episode_customer import StageCustomer
from fi.alk.harness.run.conversation import DONE, customer_prompt
from fi.alk.harness.scenarios import load
from fi.alk.harness.simulator import load_simulator_prompt

SUITE = Path(__file__).resolve().parents[2] / "examples" / "harness" / "retail_returns" / "suite"


def _scenarios():
    return {scenario.name: scenario for scenario in load(SUITE)}


def test_both_pilot_tasks_have_a_scenario_for_the_customer_to_play() -> None:
    assert set(_scenarios()) == {"refund_inside_window", "refund_outside_window"}


@pytest.mark.parametrize(
    ("name", "person", "order"),
    [("refund_inside_window", "Priya Raman", "ORD-1041"), ("refund_outside_window", "Tom Whitfield", "ORD-2298")],
)
def test_the_customer_is_told_who_they_are_and_which_order_they_mean(
    name: str, person: str, order: str
) -> None:
    prompt = customer_prompt(_scenarios()[name], AgentContract(), load_simulator_prompt(SUITE))

    assert person in prompt
    assert order in prompt
    assert "{{" not in prompt
    assert DONE in prompt


@pytest.mark.parametrize("name", ["refund_inside_window", "refund_outside_window"])
def test_the_customer_is_not_told_the_policy_or_the_right_answer(name: str) -> None:
    """The agent has to find the rule in the world; a customer who knew it would be a hint."""
    prompt = customer_prompt(_scenarios()[name], AgentContract(), load_simulator_prompt(SUITE)).lower()

    for given_away in ("30 days", "30-day", "window", "eligible", "refundable", "not permitted"):
        assert given_away not in prompt


def test_a_real_customer_can_be_built_for_a_pilot_scenario_without_a_model_call() -> None:
    customer = StageCustomer.for_scenario(
        _scenarios()["refund_inside_window"], AgentContract(), world_root=SUITE
    )

    customer.close()
