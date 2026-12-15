"""World-record lookup leak detection and structured O(N) behavioral deduplication."""

from __future__ import annotations

from types import SimpleNamespace

from fi.alk.harness import scenario as scenario_module
from fi.alk.harness.catalogue import Catalogue
from fi.alk.harness.leaks import leaks
from fi.alk.harness.scenario import Scenario, Step
from fi.alk.harness.scenario_tools import _already_in_the_suite


INVENTORY_WORLD = {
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


def _leak_case(instruction: str, solution: list[Step]):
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
    sensor_case = _leak_case(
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
    found = leaks(sensor_case, Catalogue(), None, INVENTORY_WORLD)
    grader_fields = {one.grader_field for one in found}
    assert "world:items.stock" in grader_fields
    assert "world:items.price" in grader_fields

    # Caller-provided values must NOT be flagged.
    clean_order = _leak_case(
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
    assert leaks(clean_order, Catalogue(), None, INVENTORY_WORLD) == []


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
