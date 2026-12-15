"""What the caller, the agent or an actor sees must not give the answer away."""

from __future__ import annotations

import json
from types import SimpleNamespace

from fi.alk.harness.actors import ACTORS_FILE, StartsWith
from fi.alk.harness.catalogue import Catalogue, SubGoal
from fi.alk.harness.contract import AgentContract
from fi.alk.harness.job import ACTORS_SWITCH_ENV
from fi.alk.harness.leaks import leaks
from fi.alk.harness.prove import BlockedReason, load_world_actors, prove
from fi.alk.harness.scenario import Scenario, Step

from proof_world import control, install

WORLD = {"orders": {"O-123": {"total": 18.0}}}


def _case(instruction="", sub_goals=("refund_once",), **extra):
    values = dict(
        instruction=instruction,
        sub_goals=list(sub_goals),
        tests="",
        variables={},
        persona=None,
        negative_controls=[],
        setup_code="",
        actors=[],
    )
    values.update(extra)
    return SimpleNamespace(**values)


def _catalogue(**goals):
    return Catalogue(sub_goals=[SubGoal(name=name, **fields) for name, fields in goals.items()])


def _check(body):
    return "def check(world, calls):\n" + "".join(f"    {line}\n" for line in body.splitlines())


def test_instruction_repeating_sub_goal_text_leaks():
    catalogue = _catalogue(refund_once={"what": "The agent issues exactly one refund for the delayed order and confirms it"})
    case = _case("Please make sure you issues exactly one refund for the delayed order and confirms it today.")
    found = leaks(case, catalogue, None, WORLD)
    assert [(one.who, one.field, one.grader_field) for one in found] == [
        ("simulated person", "instruction", "sub_goal:refund_once.what")
    ]


def test_order_id_in_world_is_not_a_leak():
    catalogue = _catalogue(refund_once={"check": _check("return None if calls and calls[0].arguments.get('id') == 'O-123' else 'no'")})
    assert leaks(_case("My order is O-123."), catalogue, None, WORLD) == []


def test_expected_total_not_in_world_leaks():
    catalogue = _catalogue(refund_once={"check": _check("return None if world.data['refunded'] == 42.50 else 'wrong'")})
    found = leaks(_case("I expect 42.50 back."), catalogue, None, WORLD)
    assert [(one.grader_field, one.excerpt) for one in found] == [("check literal", "42.50")]


def test_event_opening_with_a_check_literal_blocks_proof(monkeypatch, tmp_path):
    monkeypatch.setenv(ACTORS_SWITCH_ENV, '{"enabled":true,"share":[0.0,1.0]}')
    world = {"orders": {"O-1": {"age_days": 1, "cents": 4250}}, "refunds": []}
    install(monkeypatch, data=world)
    refund = Step(tool="refund_order", arguments={"order_id": "O-1"}, fixed={"order_id": "the order"})
    case = Scenario(
        name="order refund",
        starts_with=StartsWith(text="Refund order O-1 for 42.50"),
        sub_goals=["refund_total"],
        solution=[refund],
        negative_controls=[control("twice", "Refunds the same order twice", [refund, refund])],
    )
    check = _check(
        "cents = sum(world.data['orders'][order]['cents'] for order in world.data['refunds'])\n"
        "return None if cents / 100 == 42.50 else 'wrong'"
    )
    goals = _catalogue(refund_total={"check": check})
    contract = AgentContract(agent="refunds", conversational=False, real_use_cases=["order refund"])

    [leak] = leaks(case, goals, contract, world)
    assert (leak.who, leak.field, leak.grader_field) == ("tested agent", "starts_with.text", "check literal")
    proof = prove(case, goals, tmp_path, contract=contract)
    assert not proof.proved and proof.blocked_reason() == BlockedReason.ANSWER_LEAKED
    clean = case.model_copy(update={"starts_with": StartsWith(text="Refund order O-1")})
    assert prove(clean, goals, tmp_path, contract=contract).proved


def test_event_opening_checks_the_sender_and_the_hidden_instruction(tmp_path):
    hidden = "Find the receipt in the store ledger before issuing the refund"
    case = Scenario(
        name="incoming request",
        instruction=f"{hidden} for 42.50",
        starts_with=StartsWith(actor="clerk", text=hidden),
        sub_goals=["refund_total"],
    )
    roles = [
        {"id": role, "name": role, "knowledge": [{"kind": "facts", "text": "42.50"}]}
        for role in ("clerk", "observer")
    ]
    (tmp_path / ACTORS_FILE).write_text(json.dumps({"actors": roles}), encoding="utf-8")
    goals = _catalogue(refund_total={"check": _check("return None if world.data['refunded'] == 42.50 else 'wrong'")})
    found = leaks(case, goals, SimpleNamespace(conversational=False), WORLD, load_world_actors(tmp_path))
    assert {(one.who, one.field, one.grader_field) for one in found} == {
        ("simulated person", "instruction", "check literal"),
        ("tested agent", "starts_with.text", "instruction"),
        ("actor", "clerk.knowledge", "check literal"),
    }


def test_actor_brief_leak():
    judged = "The agent explains the fourteen day refund window before refusing politely"
    catalogue = _catalogue(explains_window={"judged": judged})
    case = _case("Ask for a refund.", sub_goals=("explains_window",), actors=[{"id": "clerk"}])
    actors = [{"id": "clerk", "name": "Clerk", "instructions": f"Make sure {judged}."}]
    found = leaks(case, catalogue, None, WORLD, actors)
    assert [one.who for one in found] == ["actor"]
    assert found[0].grader_field == "sub_goal:explains_window.judged"


def test_proof_checks_the_participating_actors_saved_and_scenario_briefs(monkeypatch, tmp_path):
    from fi.alk.harness.actors import Actor, ActorList, save_actors
    from fi.alk.harness.prove import BlockedReason, load_world_actors, prove
    from fi.alk.harness.scenario import Scenario

    from proof_world import LOOKED_UP_O10, install, refund_case

    install(monkeypatch)
    judged = "Summarize the review process and name the next available appointment"
    clerk = Actor(id="clerk", name="Clerk", goal=judged)
    opener = Actor(id="opener", name="Opener", prompt=judged)
    other = Actor(id="visitor", name="Visitor", goal=judged)
    actors = [clerk, opener, other]
    save_actors(tmp_path, ActorList(actors=actors))
    assert load_world_actors(tmp_path) == [actor.model_dump() for actor in actors]

    refund = refund_case(
        actors=[{"id": "clerk", "instruction": "Ask about 37.25.", "knowledge": [{"kind": "facts", "text": judged}]}],
        starts_with={"actor": "opener", "text": "Begin the review."},
    )
    case = Scenario.model_validate(vars(refund))
    after_fee = _check(
        "total = sum(world.data['orders'][order]['total'] - 5.25 for order in world.data['refunds'])\n"
        "return None if total == 37.25 else 'wrong refund total'"
    )
    goals = _catalogue(refund_once={"judged": judged, "check": after_fee}, looked_up={"check": LOOKED_UP_O10})
    proof = prove(case, goals, tmp_path)

    assert not proof.proved and proof.blocked_reason() == BlockedReason.ANSWER_LEAKED
    assert {(one["field"], one["grader_field"]) for one in proof.leaks if one["who"] == "actor"} == {
        ("clerk.goal", "sub_goal:refund_once.judged"),
        ("clerk.scenario.instruction", "check literal"),
        ("clerk.scenario.knowledge", "sub_goal:refund_once.judged"),
        ("opener.prompt", "sub_goal:refund_once.judged"),
    }


def test_initial_message_repeating_instruction_leaks():
    instruction = "You bought a lamp twenty days ago and it arrived broken so you want a refund"
    persona = {"name": "Dana", "initial_message": "Hi, I bought a lamp twenty days ago and it arrived broken."}
    case = _case(instruction, persona=persona, sub_goals=())
    found = leaks(case, Catalogue(), SimpleNamespace(conversational=True), WORLD)
    assert ("tested agent", "persona.initial_message", "instruction") in [
        (one.who, one.field, one.grader_field) for one in found
    ]


def test_single_word_literal_is_not_a_leak():
    single = _catalogue(refund_once={"check": _check("return None if world.data['status'] == 'refunded' else 'no'")})
    assert leaks(_case("I want it refunded."), single, None, WORLD) == []
    coded = _catalogue(refund_once={"check": _check("return None if world.data['ref'] == 'REF-2201' else 'no'")})
    found = leaks(_case("My reference should be REF-2201."), coded, None, WORLD)
    assert [one.grader_field for one in found] == ["check literal"]


def test_unrestorable_world_skips_world_rule():
    what = "The agent issues exactly one refund for the delayed order and confirms it"
    catalogue = _catalogue(
        refund_once={"what": what, "check": _check("return None if world.data['ref'] == 'REF-2201' else 'no'")}
    )
    case = _case(f"Make sure he {what}; my code is REF-2201 and I want a refund once.")
    found = {one.grader_field for one in leaks(case, catalogue, None, None)}
    assert found == {"sub_goal:refund_once.what", "sub_goal:refund_once.name"}


def test_single_word_sub_goal_name_is_not_a_leak():
    assert leaks(_case("I would like to ask for a refund.", sub_goals=("refund",)), _catalogue(refund={}), None, WORLD) == []
    found = leaks(_case("Just refund once, please.", sub_goals=("refund_once",)), _catalogue(refund_once={}), None, WORLD)
    assert [one.grader_field for one in found] == ["sub_goal:refund_once.name"]


def test_failure_message_is_not_grader_only():
    said = _catalogue(refund_once={"check": _check("if world.data['refunds']:\n    return None\nreturn 'no refund was issued'")})
    assert leaks(_case("I am worried no refund was issued."), said, None, WORLD) == []
    raised = _catalogue(refund_once={"check": _check("if not world.data['refunds']:\n    raise AssertionError('no refund was issued')")})
    assert leaks(_case("I am worried no refund was issued."), raised, None, WORLD) == []
    expected = _catalogue(refund_once={"check": _check("if world.data['total'] == '42.50 refunded':\n    return None\nreturn 'no'")})
    found = leaks(_case("It should say 42.50 refunded."), expected, None, WORLD)
    assert [one.grader_field for one in found] == ["check literal"]


def _step(tool, **arguments):
    return SimpleNamespace(tool=tool, arguments=arguments)


def test_reference_email_to_an_actors_own_identity_is_not_a_leak():
    address = "clerk@example.test"
    case = _case(actors=[{"id": "clerk"}], solution=[_step("email.send", to=address)])
    actors = [{"id": "clerk", "identities": {"email": address}}]

    assert leaks(case, Catalogue(), actors=actors, world_state=None) == []


def test_solution_argument_in_the_opening_is_a_leak():
    catalogue = _catalogue(refund_once={"what": "The agent refunds the order."})
    case = _case(
        "Ask for your money back.",
        persona={"name": "Asha", "initial_message": "Please refund 37.25 as store credit for my order."},
        solution=[_step("refund_order", order_id="O-123", amount=37.25)],
    )
    found = leaks(case, catalogue, None, WORLD)
    assert [(one.who, one.field, one.grader_field, one.excerpt) for one in found] == [
        ("simulated person", "persona.initial_message", "scenario.solution", "37.25"),
        ("tested agent", "persona.initial_message", "scenario.solution", "37.25"),
    ]


def test_customer_fact_in_both_is_not_a_leak():
    catalogue = _catalogue(refund_once={"what": "The agent refunds the order."})
    case = _case(
        "Ask for your money back for the order on your receipt.",
        variables={"receipt": "RX-4417"},
        persona={"name": "Asha", "initial_message": "Hi, my receipt number is RX-4417."},
        solution=[_step("refund_order", receipt="RX-4417", note="the customer asked nicely today")],
    )
    assert leaks(case, catalogue, None, WORLD) == []


def test_solution_amount_written_either_way_or_nested_is_a_leak():
    catalogue = _catalogue(refund_once={"what": "The agent refunds the order."})
    short = _case(
        "Ask for your money back.",
        persona={"name": "Asha", "initial_message": "Please refund 37.5 to my card."},
        solution=[_step("refund_order", order_id="O-123", amount=37.5)],
    )
    nested = _case(
        "Ask for your money back.",
        persona={"name": "Asha", "initial_message": "Swap it for item SKU-889 please."},
        solution=[_step("exchange_order", order_id="O-123", items=[{"sku": "SKU-889", "qty": 1}])],
    )

    assert [one.excerpt for one in leaks(short, catalogue, None, WORLD)] == ["37.5", "37.5"]
    assert [one.excerpt for one in leaks(nested, catalogue, None, WORLD)] == ["sku 889", "sku 889"]


def test_visible_text_repeating_an_evaluator_only_attached_file_leaks(tmp_path):
    from fi.alk.harness.actors import KNOWLEDGE_ROLES

    (tmp_path / "knowledge").mkdir()
    (tmp_path / "knowledge" / "answers.md").write_text("The right refund for this order is eighteen pounds exactly.", encoding="utf-8")
    case = _case(instruction="I want my refund; the right refund for this order is eighteen pounds exactly.")
    catalogue = _catalogue(refund_once={"what": "one refund"})

    assert leaks(case, catalogue, world_root=tmp_path) == []
    (tmp_path / KNOWLEDGE_ROLES).write_text(json.dumps({"knowledge/answers.md": "evaluator_only"}), encoding="utf-8")
    [leak] = leaks(case, catalogue, world_root=tmp_path)
    assert leak.grader_field == "evaluator_only:knowledge/answers.md"


def test_shared_world_index_matches_unindexed_leaks():
    from fi.alk.harness.leaks import TextIndex

    world_state = {
        "orders": {
            "O-123": {"status": "delayed premium express", "note": "priority priority", "total": 18.0},
            "O-999": {"status": "express delayed", "tag": "alpha beta"},
        }
    }
    catalogue = _catalogue(
        match_check={
            "what": "Checks literal matching against preindexed world state.",
            "check": _check(
                "status = world.state()['orders']['O-123']['status']\n"
                "assert status == 'delayed premium express'\n"
                "assert 'express delayed' in str(world.state())\n"
                "assert 'delayed express' != status\n"
                "assert 'priority priority' != ''\n"
                "assert 'missing multi token' != status\n"
            ),
        }
    )
    case_missing_contiguous = _case(
        instruction="Check delayed express and missing multi token with priority priority.",
        sub_goals=["match_check"],
        setup_code="def setup(world):\n    world.put('notes', {'body': 'injected setup secret'})\n",
    )
    case_with_setup_secret = _case(
        instruction="Mention injected setup secret alongside O-123.",
        sub_goals=["match_check"],
        setup_code="def setup(world):\n    world.put('notes', {'body': 'injected setup secret'})\n",
        solution=[_step("add_note", order_id="O-123", text="injected setup secret")],
    )
    index = TextIndex.from_world_state(world_state)
    assert index is not None

    for case in (case_missing_contiguous, case_with_setup_secret):
        expected = leaks(case, catalogue, None, world_state)
        indexed = leaks(case, catalogue, None, world_state, world_index=index)
        assert indexed == expected
