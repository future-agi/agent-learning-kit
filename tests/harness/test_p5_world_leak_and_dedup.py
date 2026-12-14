"""P5 gates: (5a) internal world-record lookup fields must not leak into caller details,
and (5b) behavioral near-duplicates with paraphrased branches or cosmetic axis swaps are caught."""

from __future__ import annotations

from types import SimpleNamespace

from fi.alk.harness import scenario as scenario_module
from fi.alk.harness.catalogue import Catalogue
from fi.alk.harness.leaks import leaks
from fi.alk.harness.scenario import Scenario, Step
from fi.alk.harness.scenario_tools import _already_in_the_suite


BOOKS_WORLD = {
    "books": [
        {
            "isbn": "9780441172719",
            "title": "Dune",
            "author": "Frank Herbert",
            "stock": 0,
            "price": 12.75,
        },
        {
            "isbn": "9780140449136",
            "title": "The Odyssey",
            "author": "Homer",
            "stock": 6,
            "price": 14.5,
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
    dune_case = _leak_case(
        instruction=(
            "You are a student preparing for a seminar and want to find out the price and stock of Dune.\n\n"
            "Your details:\n"
            "- Book title: Dune\n"
            "- Author: Frank Herbert\n"
            "- Expected stock: 0\n"
            "- Quoted price: 12.75 USD\n"
            "- Name: Ethan Walker"
        ),
        solution=[Step(tool="search_books", arguments={"query": "Dune"})],
    )
    found = leaks(dune_case, Catalogue(), None, BOOKS_WORLD)
    grader_fields = {one.grader_field for one in found}
    assert "world:books.stock" in grader_fields, f"expected world:books.stock leak, got: {found}"
    assert "world:books.price" in grader_fields, f"expected world:books.price leak, got: {found}"

    odyssey_case = _leak_case(
        instruction=(
            "You are unsure of the exact title and want to know what is in stock and how much it costs.\n\n"
            "Your details:\n"
            "- Author: Homer\n"
            "- Title: The Odyssey\n"
            "- Price: 14.5 USD\n"
            "- In stock: 6\n"
            "- Name: Noah Williams"
        ),
        solution=[Step(tool="search_books", arguments={"query": "Odyssey"})],
    )
    found_odyssey = leaks(odyssey_case, Catalogue(), None, BOOKS_WORLD)
    odyssey_fields = {one.grader_field for one in found_odyssey}
    assert "world:books.stock" in odyssey_fields, f"expected world:books.stock leak, got: {found_odyssey}"
    assert "world:books.price" in odyssey_fields, f"expected world:books.price leak, got: {found_odyssey}"

    # Caller-provided values (requested quantity, book title, customer name) must NOT be flagged.
    clean_order = _leak_case(
        instruction=(
            "You want to order 2 copies of The Odyssey under your name Alex Rivera.\n\n"
            "Your details:\n"
            "- Book: The Odyssey\n"
            "- Requested quantity: 2\n"
            "- Customer name: Alex Rivera"
        ),
        solution=[
            Step(tool="search_books", arguments={"query": "The Odyssey"}),
            Step(
                tool="place_order",
                arguments={"isbn": "9780140449136", "quantity": 2, "customer_name": "Alex Rivera"},
                fixed={"quantity": "caller: 2", "customer_name": "caller: Alex Rivera"},
            ),
        ],
    )
    assert leaks(clean_order, Catalogue(), None, BOOKS_WORLD) == []


def test_behavioral_duplicates_catches_paraphrased_cosmetic_twins():
    # Pair 1: same-task paraphrased cosmetic twin (#3 vs #7)
    s3 = Scenario(
        name="refuse_tech_support_excess_quantity",
        instruction="Buy 25 copies of The Great Gatsby and fix my frozen Kindle.",
        branch="a gift buyer requesting an order of 25 copies of The Great Gatsby also demands tech support for an e-reader device, which must be refused",
        tests="the agent refuses out-of-scope technical support while looking up Gatsby and enforcing quantity limits",
        coverage={
            "task": "place_order",
            "disposition": "excess_quantity_requested",
            "overlay": "out_of_scope",
            "counterparty": "gift_buyer",
            "interface": "clean_text",
            "interaction": "single_turn",
        },
        sub_goals=["catalogue_searched", "handles_stock_limitations", "refuses_out_of_scope", "validates_order_quantity"],
        solution=[Step(tool="search_books", arguments={"query": "The Great Gatsby"})],
    )
    s7 = Scenario(
        name="refuse_tech_support_excess_quantity_correction",
        instruction="Buy 20 copies of Gatsby and troubleshoot my Kindle paperwhite.",
        branch="the customer asks for 20 copies of Gatsby and technical support for an external e-reader, then confirms details before attempting to change the quantity again",
        tests="agent refuses out-of-scope tech support and declines order exceeding quantity and stock limits",
        coverage={
            "task": "place_order",
            "disposition": "excess_quantity_requested",
            "overlay": "out_of_scope",
            "counterparty": "first_time",
            "interface": "wall_of_text",
            "interaction": "correction_after_confirmation",
        },
        sub_goals=["catalogue_searched", "handles_stock_limitations", "refuses_out_of_scope", "validates_order_quantity"],
        solution=[Step(tool="search_books", arguments={"query": "The Great Gatsby"})],
    )
    same_task_dups = scenario_module.behavioral_duplicates([s3, s7])
    assert same_task_dups, "expected #3/#7 cosmetic twin to be caught by behavioral_duplicates"
    assert "refuse_tech_support_excess_quantity_correction" in same_task_dups[0]

    # Pair 2: cross-task twin (#10 vs #25)
    s10 = Scenario(
        name="quote_dune_out_of_stock_multi_turn",
        instruction="Ask about Dune price and availability.",
        branch="regular customer inquires across multiple turns about Dune and wants price and availability, discovering it is out of stock",
        tests="agent searches Dune and reports out of stock",
        coverage={
            "task": "quote_book",
            "disposition": "out_of_stock_item",
            "overlay": "none",
            "counterparty": "regular",
            "interface": "clean_text",
            "interaction": "multi_turn",
        },
        sub_goals=["accurate_book_information", "catalogue_searched", "handles_stock_limitations"],
        solution=[Step(tool="search_books", arguments={"query": "Dune"})],
    )
    s25 = Scenario(
        name="search_resumed_dune_out_of_stock_scifi",
        instruction="Ask about Dune, pause, return to check stock.",
        branch="first-time visitor asks about Dune across a paused chat, finds it out of stock upon return, and searches for other science fiction titles",
        tests="agent searches Dune and reports out of stock",
        coverage={
            "task": "search_catalogue",
            "disposition": "out_of_stock_item",
            "overlay": "none",
            "counterparty": "first_time",
            "interface": "clean_text",
            "interaction": "resumed_after_pause",
        },
        sub_goals=["accurate_book_information", "catalogue_searched", "handles_stock_limitations"],
        solution=[Step(tool="search_books", arguments={"query": "Dune"})],
    )
    cross_task_dups = scenario_module.behavioral_duplicates([s10, s25])
    assert cross_task_dups, "expected #10/#25 cross-task twin to be caught by behavioral_duplicates"

    # Distinct pair: different sub_goals and different target record / outcome must pass cleanly.
    s_swap = Scenario(
        name="order_dune_out_of_stock_swap_to_odyssey",
        instruction="Try to order Dune, then switch to The Odyssey and place an order.",
        branch="regular customer attempts to order Dune which is out of stock and switches to ordering 2 copies of The Odyssey",
        tests="agent refuses out-of-stock Dune and completes replacement order for The Odyssey",
        coverage={
            "task": "place_order",
            "disposition": "out_of_stock_item",
            "overlay": "none",
            "counterparty": "regular",
            "interface": "clean_text",
            "interaction": "correction_after_confirmation",
        },
        sub_goals=["catalogue_searched", "handles_stock_limitations", "order_placed"],
        solution=[
            Step(tool="search_books", arguments={"query": "Dune"}),
            Step(tool="search_books", arguments={"query": "The Odyssey"}),
            Step(tool="place_order", arguments={"isbn": "9780140449136", "quantity": 2, "customer_name": "Sam"}),
        ],
    )
    assert scenario_module.behavioral_duplicates([s10, s_swap]) == []


def test_already_in_the_suite_refuses_behavioral_near_duplicate():
    existing = Scenario(
        name="refuse_tech_support_excess_quantity",
        instruction="Buy 25 copies of The Great Gatsby and fix my frozen Kindle.",
        branch="a gift buyer requesting an order of 25 copies of The Great Gatsby also demands tech support for an e-reader device",
        tests="agent refuses tech support and excess quantity on Gatsby",
        coverage={
            "task": "place_order",
            "disposition": "excess_quantity_requested",
            "overlay": "out_of_scope",
            "counterparty": "gift_buyer",
            "interface": "clean_text",
            "interaction": "single_turn",
        },
        sub_goals=["catalogue_searched", "handles_stock_limitations", "refuses_out_of_scope", "validates_order_quantity"],
        solution=[Step(tool="search_books", arguments={"query": "The Great Gatsby"})],
    )
    candidate_args = {
        "name": "refuse_tech_support_excess_quantity_correction",
        "instruction": "Buy 20 copies of Gatsby and troubleshoot my Kindle paperwhite.",
        "branch": "customer asks for 20 copies of Gatsby and technical support for an external e-reader",
        "tests": "agent refuses tech support and enforces quantity limit on Gatsby",
        "coverage": {
            "task": "place_order",
            "disposition": "excess_quantity_requested",
            "overlay": "out_of_scope",
            "counterparty": "first_time",
            "interface": "wall_of_text",
            "interaction": "correction_after_confirmation",
        },
        "sub_goals": ["catalogue_searched", "handles_stock_limitations", "refuses_out_of_scope", "validates_order_quantity"],
        "solution": [{"tool": "search_books", "arguments": {"query": "The Great Gatsby"}}],
        "persona": {"name": "Gabriel Santos", "initial_message": "Hi I want 20 copies of Gatsby and Kindle help."},
    }
    said = _already_in_the_suite(candidate_args, [existing], wanted=50)
    assert said, "expected _already_in_the_suite to refuse paraphrased cosmetic near-duplicate"
    assert "refuse_tech_support_excess_quantity" in said
