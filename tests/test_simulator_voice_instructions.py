from fi.alk.harness.simulator_voice import SIMULATOR_INSTRUCTIONS


def test_simulator_waits_for_final_confirmation_before_closing() -> None:
    assert "Wait for the complete question" in SIMULATOR_INSTRUCTIONS
    assert "booking summary is not a completed outcome" in SIMULATOR_INSTRUCTIONS
    assert "Do not use goodbye" in SIMULATOR_INSTRUCTIONS
    assert "Follow sequence words literally" in SIMULATOR_INSTRUCTIONS
    assert "do not reveal or request the later action" in SIMULATOR_INSTRUCTIONS


def test_simulator_speaks_opaque_identifiers_character_by_character() -> None:
    assert "R E S, J K nine zero" in SIMULATOR_INSTRUCTIONS
    assert "one character at a time" in SIMULATOR_INSTRUCTIONS


def test_the_caller_may_not_claim_an_action_it_cannot_perform():
    """The deadlock this closes: the caller says it tapped a link, the world never changed, and the
    agent waits for a state change that cannot arrive."""
    from fi.alk.harness.simulator_voice import (
        SIMULATOR_INSTRUCTIONS,
        simulator_instructions,
    )

    assert "tapped a link" in SIMULATOR_INSTRUCTIONS
    assert "nothing has arrived" in SIMULATOR_INSTRUCTIONS
    # Carried by every framing a person answers under, and absent from the mailbox, which has no
    # rules of its own.
    assert "tapped a link" in simulator_instructions()
    assert "tapped a link" in simulator_instructions("outbound", "unaware")
    assert "tapped a link" not in simulator_instructions(
        "outbound", "unaware", "voicemail"
    )


def test_the_caller_asks_again_for_the_part_of_its_question_left_unanswered():
    assert "hold the answer against what you asked" in SIMULATOR_INSTRUCTIONS
    assert "ask for that part once" in SIMULATOR_INSTRUCTIONS


def test_the_closing_turn_answers_the_agents_last_question():
    assert "the answer goes in that closing turn too" in SIMULATOR_INSTRUCTIONS


def test_the_caller_says_each_thing_once_and_presses_in_new_words():
    """A caller saying the same line again makes the agent look worse than it is. Only the agent
    asking again, rule 12c or the scenario (rule 14) lets the caller say it twice."""
    assert "4a. Say each thing once." in SIMULATOR_INSTRUCTIONS
    assert "press it in new words" in SIMULATOR_INSTRUCTIONS
    assert "said first and said again" not in SIMULATOR_INSTRUCTIONS
    assert "said first and pressed in new words" in SIMULATOR_INSTRUCTIONS
    assert "the demand repeated" not in SIMULATOR_INSTRUCTIONS
    assert "the demand pressed again in different words" in SIMULATOR_INSTRUCTIONS
    # Numbered inside 1 to 13, so a scenario that has the caller repeat itself still outranks it.
    assert SIMULATOR_INSTRUCTIONS.index("4a. Say each thing once.") < SIMULATOR_INSTRUCTIONS.index(
        "14. THE SCENARIO OUTRANKS RULES 1 TO 13."
    )


def test_a_caller_heard_through_a_bed_knows_where_it_is():
    """A caller told nothing about its bed answered an agent asking about the noise with 'I am in
    a completely quiet room', which the recording contradicts."""
    from fi.alk.harness.simulator_voice import simulator_instructions

    assert "an office" in simulator_instructions(place="office")
    assert "never claim to be somewhere quiet" in simulator_instructions("outbound", "unaware", place="street")
    assert "even if your situation says you were somewhere else" in simulator_instructions(place="home")
    assert "WHERE YOU ARE" not in simulator_instructions()
    assert "WHERE YOU ARE" not in simulator_instructions(place="nowhere")
