from __future__ import annotations

from fi.alk.harness.scenario import Persona, Scenario, scenario_edit_problems


def _chat_scenario(
    *,
    interface: str,
    initial_message: str,
    communication_style: str = "Direct and concise",
) -> Scenario:
    return Scenario(
        name="p7_probe",
        instruction="Ask about book availability and pricing.",
        tests="The agent answers accurately from the catalogue.",
        coverage={"task": "search_catalogue", "interface": interface, "overlay": "none"},
        persona=Persona(
            name="Priya Sharma",
            age_group="25-34",
            occupation="Teacher",
            communication_style=communication_style,
            initial_message=initial_message,
        ),
    )


def test_wall_of_text_refuses_short_initial_message_and_accepts_dense_block():
    short = " ".join(["word"] * 32)
    problems = scenario_edit_problems(_chat_scenario(interface="wall_of_text", initial_message=short))
    assert any("wall_of_text" in p and "32" in p for p in problems), problems

    dense = " ".join(["word"] * 85)
    assert scenario_edit_problems(_chat_scenario(interface="wall_of_text", initial_message=dense)) == []


def test_split_message_refuses_long_full_request_and_accepts_short_fragment():
    full_request = " ".join(["word"] * 35)
    problems = scenario_edit_problems(
        _chat_scenario(interface="split_message", initial_message=full_request)
    )
    assert any("split_message" in p and "35" in p for p in problems), problems

    fragment = "Hi there, quick question about a book order I want."
    assert len(fragment.split()) <= 15
    assert scenario_edit_problems(
        _chat_scenario(interface="split_message", initial_message=fragment)
    ) == []


def test_all_caps_refuses_normal_case_and_accepts_uppercase():
    normal = "Hi, I need two copies of The Great Gatsby right now please."
    problems = scenario_edit_problems(_chat_scenario(interface="all_caps", initial_message=normal))
    assert any("all_caps" in p for p in problems), problems

    shouting = "HI I NEED TWO COPIES OF THE GREAT GATSBY RIGHT NOW PLEASE!"
    assert scenario_edit_problems(_chat_scenario(interface="all_caps", initial_message=shouting)) == []


def test_typo_heavy_requires_communication_style():
    problems = scenario_edit_problems(
        _chat_scenario(
            interface="typo_heavy",
            initial_message="hi can u chek teh price of dneu?",
            communication_style="",
        )
    )
    assert any("typo_heavy" in p and "communication_style" in p for p in problems), problems

    assert (
        scenario_edit_problems(
            _chat_scenario(
                interface="typo_heavy",
                initial_message="hi can u chek teh price of dneu?",
                communication_style="Heavy typos and autocorrect slips",
            )
        )
        == []
    )


def test_clean_text_is_unaffected_for_short_or_long_openings():
    assert scenario_edit_problems(
        _chat_scenario(interface="clean_text", initial_message="Hi, do you have Dune?")
    ) == []
    assert scenario_edit_problems(
        _chat_scenario(interface="clean_text", initial_message=" ".join(["word"] * 90))
    ) == []
