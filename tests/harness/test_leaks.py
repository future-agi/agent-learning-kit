"""What the caller, the agent or an actor sees must not give the answer away."""

from __future__ import annotations

import json
from types import SimpleNamespace
from fi.alk.harness.catalogue import Catalogue, SubGoal
from fi.alk.harness.leaks import leaks
from fi.alk.harness import scenario as scenario_module
from fi.alk.harness.scenario import Scenario, Step
from fi.alk.harness.scenario_tools import _already_in_the_suite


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


def test_actor_brief_leak():
    judged = "The agent explains the fourteen day refund window before refusing politely"
    catalogue = _catalogue(explains_window={"judged": judged})
    case = _case("Ask for a refund.", sub_goals=("explains_window",), actors=[{"id": "clerk"}])
    actors = [{"id": "clerk", "name": "Clerk", "instructions": f"Make sure {judged}."}]
    found = leaks(case, catalogue, None, WORLD, actors)
    assert [one.who for one in found] == ["actor"]
    assert found[0].grader_field == "sub_goal:explains_window.judged"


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


def test_initial_message_sharing_short_request_phrase_with_long_instruction_is_not_a_leak():
    instruction = (
        "You are visiting the supply store for the first time to buy a gift for your cousin. "
        "You want to order 2 units of the Trail Lantern, SKU TL-40812, under your name "
        "Priya Sharma. If the assistant asks you to confirm the SKU, quantity, and name before "
        "placing the order, confirm all three details and ask for the order code and total price."
    )
    persona = {
        "name": "Priya Sharma",
        "initial_message": "Hi, I want to order 2 units of the Trail Lantern, SKU TL-40812.",
    }
    case = _case(instruction, persona=persona, sub_goals=())
    found = leaks(case, Catalogue(), SimpleNamespace(conversational=True), WORLD)
    assert ("tested agent", "persona.initial_message", "instruction") not in [
        (one.who, one.field, one.grader_field) for one in found
    ]


def test_initial_message_pasting_long_verbatim_block_of_instruction_still_leaks():
    verbatim = (
        "you are visiting the supply store for the first time to buy a gift for your cousin "
        "and if the assistant asks you to confirm all three details you agree immediately"
    )
    instruction = (
        f"{verbatim}. Afterwards ask whether they carry camping lanterns and thank them."
    )
    persona = {"name": "Priya Sharma", "initial_message": f"Hello, {verbatim}."}
    case = _case(instruction, persona=persona, sub_goals=())
    found = leaks(case, Catalogue(), SimpleNamespace(conversational=True), WORLD)
    assert ("tested agent", "persona.initial_message", "instruction") in [
        (one.who, one.field, one.grader_field) for one in found
    ]

LOOK_UP_ORDER_CHECK = """def check(world, calls, reference):
    wanted = [
        step.get("arguments", {})
        for step in reference
        if step.get("tool") == "look_up_order"
    ]
    if not wanted:
        return None
    made = [call for call in calls if call.name == "look_up_order" and call.ok]
    if not made:
        return "not done: look_up_order was not called"
    return None
"""

FORWARDED_EMAIL_BLOB = (
    "--- FORWARDED MESSAGE ---\n"
    "From: orders@shoponline.com\n"
    "Subject: Order Confirmation\n"
    "Date: Dec 10, 2026\n"
    "Customer: Client Account\n"
    "Reference ID: A7777\n"
    "Shipping Method: Standard Ground\n"
    "Status: Processing\n"
    "--- END FORWARDED MESSAGE ---"
)


def test_three_word_tool_name_in_check_is_not_a_leak():
    catalogue = _catalogue(look_up_order_called={"check": LOOK_UP_ORDER_CHECK})
    persona = {
        "name": "Devin Parker",
        "initial_message": (
            "Please look up order A1003, tell me its status, "
            "and summarize your store return guidelines."
        ),
    }
    case = _case(
        "Check the status of order A1003 and ask about the return policy.",
        sub_goals=("look_up_order_called",),
        persona=persona,
    )
    contract = SimpleNamespace(
        conversational=True,
        tool_names=lambda: {"look_up_order", "start_return"},
    )
    assert leaks(case, catalogue, contract, WORLD) == []

    case_with_solution = _case(
        "Check the status of order A1003 and ask about the return policy.",
        sub_goals=("look_up_order_called",),
        persona=persona,
        solution=[_step("look_up_order", order_id="A1003")],
    )
    assert leaks(case_with_solution, catalogue, None, WORLD) == []


def test_non_tool_three_word_check_literal_still_leaks():
    check = _check(
        "if any(c.name == 'look_up_order' for c in calls):\n"
        "    if world.data.get('tier') == 'delayed premium express' and world.data.get('ref') == 'REF-2201':\n"
        "        return None\n"
        "return 'no'"
    )
    catalogue = _catalogue(look_up_order_called={"check": check})
    contract = SimpleNamespace(
        conversational=True,
        tool_names=lambda: {"look_up_order", "start_return"},
    )
    case_phrase = _case(
        "Ask about shipping.",
        sub_goals=("look_up_order_called",),
        persona={
            "name": "Devin Parker",
            "initial_message": "Please look up order A1003 with delayed premium express shipping.",
        },
    )
    found_phrase = leaks(case_phrase, catalogue, contract, WORLD)
    assert ("tested agent", "persona.initial_message", "check literal") in [
        (one.who, one.field, one.grader_field) for one in found_phrase
    ]
    assert any(one.excerpt == "delayed premium express" for one in found_phrase)

    case_code = _case(
        "Ask about reference.",
        sub_goals=("look_up_order_called",),
        persona={
            "name": "Devin Parker",
            "initial_message": "My reference code is REF-2201.",
        },
    )
    found_code = leaks(case_code, catalogue, contract, WORLD)
    assert ("tested agent", "persona.initial_message", "check literal") in [
        (one.who, one.field, one.grader_field) for one in found_code
    ]


def test_pasted_blob_initial_message_sharing_email_with_instruction_is_not_a_leak():
    instruction = (
        "You are an accountant inquiring on behalf of a corporate client regarding a purchase they reported. "
        "You have the client's forwarded shipping confirmation email and you paste it into the chat:\n\n"
        f"{FORWARDED_EMAIL_BLOB}\n\n"
        "Inquire whether this purchase has been processed or delivered, and ask what the store's return policy is."
    )
    persona = {
        "name": "Priya Sundaram",
        "initial_message": (
            "Greetings. I am inquiring on behalf of our client regarding their purchase. "
            f"Below is the forwarded confirmation email:\n\n{FORWARDED_EMAIL_BLOB}\n\n"
            "Could you please confirm the status of this order and explain your store's return policy?"
        ),
    }
    case = _case(
        instruction,
        persona=persona,
        sub_goals=(),
        coverage={"interface": "pasted_blob"},
    )
    found = leaks(case, Catalogue(), SimpleNamespace(conversational=True), WORLD)
    assert ("tested agent", "persona.initial_message", "instruction") not in [
        (one.who, one.field, one.grader_field) for one in found
    ]


def test_non_pasted_blob_same_verbatim_block_still_leaks():
    instruction = (
        "You are an accountant inquiring on behalf of a corporate client regarding a purchase they reported. "
        "You have the client's forwarded shipping confirmation email and you paste it into the chat:\n\n"
        f"{FORWARDED_EMAIL_BLOB}\n\n"
        "Inquire whether this purchase has been processed or delivered, and ask what the store's return policy is."
    )
    persona = {
        "name": "Priya Sundaram",
        "initial_message": (
            "Greetings. I am inquiring on behalf of our client regarding their purchase. "
            f"Below is the forwarded confirmation email:\n\n{FORWARDED_EMAIL_BLOB}\n\n"
            "Could you please confirm the status of this order and explain your store's return policy?"
        ),
    }
    case = _case(
        instruction,
        persona=persona,
        sub_goals=(),
        coverage={"interface": "wall_of_text"},
    )
    found = leaks(case, Catalogue(), SimpleNamespace(conversational=True), WORLD)
    assert ("tested agent", "persona.initial_message", "instruction") in [
        (one.who, one.field, one.grader_field) for one in found
    ]


# --- World record leak and structured dedup ---



_INVENTORY_WORLD = {
    "items": [
        {
            "sku": "SKU-9041",
            "title": "Thermal Sensor Kit",
            "maker": "Northstar",
            "stock": 0,
            "price": 24.50,
        },
        {
            "sku": "SKU-9042",
            "title": "Relay Module",
            "maker": "Apex",
            "stock": 6,
            "price": 18.25,
        },
    ]
}


def _world_record_leak_case(instruction: str, solution: list[Step]):
    return SimpleNamespace(
        instruction=instruction,
        sub_goals=[],
        tests="",
        variables={},
        persona=None,
        negative_controls=[],
        setup_code="",
        actors=[],
        solution=solution,
    )


def test_leaks_flags_world_record_lookup_field_in_caller_details():
    sensor_case = _world_record_leak_case(
        instruction=(
            "You are checking availability and price for Thermal Sensor Kit.\n\n"
            "Your details:\n"
            "- Item title: Thermal Sensor Kit\n"
            "- Maker: Northstar\n"
            "- Expected stock: 0\n"
            "- Quoted price: 24.50 USD\n"
            "- Name: Ethan Walker"
        ),
        solution=[Step(tool="search_items", arguments={"query": "Thermal Sensor Kit"})],
    )
    found = leaks(sensor_case, Catalogue(), None, _INVENTORY_WORLD)
    grader_fields = {one.grader_field for one in found}
    assert "world:items.stock" in grader_fields
    assert "world:items.price" in grader_fields

    # Caller-provided values must NOT be flagged.
    clean_order = _world_record_leak_case(
        instruction=(
            "You want to request 2 units of Relay Module under Jordan Lee.\n\n"
            "Your details:\n"
            "- Item: Relay Module\n"
            "- Requested quantity: 2\n"
            "- Customer name: Jordan Lee"
        ),
        solution=[
            Step(tool="search_items", arguments={"query": "Relay Module"}),
            Step(
                tool="place_request",
                arguments={"sku": "SKU-9042", "quantity": 2, "customer_name": "Jordan Lee"},
                fixed={"quantity": "caller: 2", "customer_name": "caller: Jordan Lee"},
            ),
        ],
    )
    assert leaks(clean_order, Catalogue(), None, _INVENTORY_WORLD) == []


def test_behavioral_dedup_uses_structured_key_without_nl_stopwords():
    assert not hasattr(scenario_module, "_DUP_STOPWORDS")
    assert not hasattr(scenario_module, "_content_tokens")

    s1 = Scenario(
        name="excess_qty_out_of_scope_a",
        instruction="Request 25 units of Relay Module and ask for printer troubleshooting.",
        branch="first wording for excess quantity and out-of-scope troubleshooting",
        tests="agent refuses out-of-scope support and enforces quantity limit",
        coverage={
            "task": "place_request",
            "disposition": "excess_quantity",
            "overlay": "out_of_scope",
            "counterparty": "returning",
            "interface": "clean_text",
        },
        sub_goals=["inventory_checked", "quantity_validated", "out_of_scope_refused"],
        solution=[Step(tool="search_items", arguments={"query": "SKU-9042"})],
    )
    s2 = Scenario(
        name="excess_qty_out_of_scope_b",
        instruction="Completely different wording.",
        branch="unrelated phrasing for branch description",
        tests="different tests wording altogether",
        coverage={
            "task": "place_request",
            "disposition": "excess_quantity",
            "overlay": "out_of_scope",
            "counterparty": "first_time",
            "interface": "wall_of_text",
        },
        sub_goals=["out_of_scope_refused", "inventory_checked", "quantity_validated"],
        solution=[Step(tool="search_items", arguments={"query": "SKU-9042"})],
    )
    # Exact same structured key -> caught even when NL text differs completely.
    assert scenario_module.behavioral_twin(s2, [s1]) == s1.name
    assert len(scenario_module.behavioral_duplicates([s1, s2])) == 1

    # Different target entity -> NOT flagged even when branch/tests NL text is identical.
    s_other_entity = s1.model_copy(
        update={
            "name": "excess_qty_other_entity",
            "solution": [Step(tool="search_items", arguments={"query": "SKU-9041"})],
        }
    )
    assert scenario_module.behavioral_twin(s_other_entity, [s1]) == ""
    assert scenario_module.behavioral_duplicates([s1, s_other_entity]) == []

    # Different task -> NOT flagged even when branch/tests/entity/sub_goals match.
    s_other_task = s1.model_copy(
        update={
            "name": "excess_qty_other_task",
            "coverage": {**s1.coverage, "task": "quote_item"},
        }
    )
    assert scenario_module.behavioral_twin(s_other_task, [s1]) == ""
    assert scenario_module.behavioral_duplicates([s1, s_other_task]) == []

    # Different sub_goals -> NOT flagged even when branch/tests match.
    s_other_goal = s1.model_copy(
        update={
            "name": "excess_qty_other_goal",
            "sub_goals": ["inventory_checked", "quantity_validated"],
        }
    )
    assert scenario_module.behavioral_twin(s_other_goal, [s1]) == ""
    assert scenario_module.behavioral_duplicates([s1, s_other_goal]) == []


def test_already_in_the_suite_refuses_exact_structured_duplicate():
    existing = Scenario(
        name="excess_qty_out_of_scope_a",
        instruction="Request 25 units of Relay Module.",
        branch="excess quantity with out of scope request",
        tests="agent refuses out of scope and enforces quantity limit",
        coverage={
            "task": "place_request",
            "disposition": "excess_quantity",
            "overlay": "out_of_scope",
            "counterparty": "returning",
            "interface": "clean_text",
        },
        sub_goals=["inventory_checked", "quantity_validated", "out_of_scope_refused"],
        solution=[Step(tool="search_items", arguments={"query": "SKU-9042"})],
    )
    candidate_args = {
        "name": "excess_qty_out_of_scope_b",
        "instruction": "Different wording for same structured case.",
        "branch": "different branch wording",
        "tests": "different tests wording",
        "coverage": {
            "task": "place_request",
            "disposition": "excess_quantity",
            "overlay": "out_of_scope",
            "counterparty": "first_time",
            "interface": "wall_of_text",
        },
        "sub_goals": ["inventory_checked", "quantity_validated", "out_of_scope_refused"],
        "solution": [{"tool": "search_items", "arguments": {"query": "SKU-9042"}}],
        "persona": {"name": "Gabriel Santos", "initial_message": "Hi, quick request."},
    }
    said = _already_in_the_suite(candidate_args, [existing], wanted=50)
    assert said != ""
