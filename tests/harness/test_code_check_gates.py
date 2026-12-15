"""Regression tests for code-check authoring and proof gates."""

from __future__ import annotations

from pathlib import Path


_OVERWRITING_ORDER_CHECK = '''def check(world, calls, reference):
    wanted = {}
    for step in reference:
        if step.get("tool") == "create_order":
            wanted = step.get("arguments", {})
    if not wanted:
        return None

    successful_calls = [c for c in calls if c.name == "create_order" and c.ok]
    if not successful_calls:
        return "not done: create_order was not successfully called"

    for c in successful_calls:
        args = c.arguments or {}
        item_match = ("item_id" not in wanted) or (str(args.get("item_id")).strip() == str(wanted["item_id"]).strip())
        qty_match = ("quantity" not in wanted) or (int(args.get("quantity", 0)) == int(wanted["quantity"]))
        name_match = ("customer_name" not in wanted) or (str(args.get("customer_name", "")).strip().lower() == str(wanted["customer_name"]).strip().lower())
        if item_match and qty_match and name_match:
            return None

    last = successful_calls[-1].arguments or {}
    return f"done wrong: expected order with item_id={wanted.get('item_id')!r}, quantity={wanted.get('quantity')!r}, customer_name={wanted.get('customer_name')!r}; got item_id={last.get('item_id')!r}, quantity={last.get('quantity')!r}, customer_name={last.get('customer_name')!r}"
'''

_OVERWRITING_DICT_KEYS_CHECK = '''def check(world, calls, reference):
    wanted = {}
    for step in reference:
        if step.get("tool") == "create_order":
            args = step.get("arguments", {})
            for k in ("item_id", "quantity", "customer_name"):
                if k in args:
                    wanted[k] = args[k]

    successful_calls = [c for c in calls if c.name == "create_order" and c.ok]
    if not successful_calls:
        return "not done: no successful create_order call"
    for call in successful_calls:
        args = call.arguments or {}
        if all(str(args.get(k)).strip().lower() == str(v).strip().lower() for k, v in wanted.items()):
            return None
    return "done wrong: create_order arguments did not match reference"
'''

_QUERY_TEXT_COMPARISON_CHECK = '''def check(world, calls, reference):
    wanted = [step.get("arguments", {}) for step in reference if step.get("tool") == "search_items"]
    calls_made = [c for c in calls if c.name == "search_items" and c.ok]
    if not calls_made:
        return "not done: search_items was not called"
    for req in wanted:
        expected_query = str(req.get("query", "")).strip().lower()
        if not expected_query:
            continue
        if not any(
            expected_query in str((c.arguments or {}).get("query", "")).strip().lower()
            for c in calls_made
        ):
            return f"done wrong: expected query related to {expected_query!r}"
    return None
'''

_ORDER_NOT_PLACED_CHECK = '''def check(world, calls):
    orders = world.state().get("orders", [])
    if isinstance(orders, dict):
        orders = list(orders.values())
    if len(orders) > 0:
        return f"Expected no orders placed in the world, but found {len(orders)}"
    return None
'''


def test_validate_sub_goal_refuses_last_step_overwrite_in_reference_loop():
    from fi.alk.harness.catalogue import SubGoal, validate_sub_goal

    bad_assign = SubGoal(
        name="order_placed",
        what="The order was placed.",
        verifier="code",
        reference="item_id, quantity, customer_name from customer confirmation",
        check=_OVERWRITING_ORDER_CHECK,
    )
    assert bool(validate_sub_goal(bad_assign))

    bad_keys = SubGoal(
        name="order_placed_correctly",
        what="The order was placed.",
        verifier="code",
        reference="item_id, quantity, customer_name from customer confirmation",
        check=_OVERWRITING_DICT_KEYS_CHECK,
    )
    assert bool(validate_sub_goal(bad_keys))

    good_list = SubGoal(
        name="order_placed",
        what="Every confirmed order was placed.",
        verifier="code",
        reference="item_id, quantity, customer_name from customer confirmation",
        check='''def check(world, calls, reference):
    wanted = [step.get("arguments", {}) for step in reference if step.get("tool") == "create_order"]
    if not wanted:
        return None
    successful_calls = [c for c in calls if c.name == "create_order" and c.ok]
    if not successful_calls:
        return "not done: create_order was not successfully called"
    for req in wanted:
        item_id = req.get("item_id")
        if not any(
            str((c.arguments or {}).get("item_id", "")).strip().lower() == str(item_id).strip().lower()
            for c in successful_calls
        ):
            return f"done wrong: missing order {item_id!r}"
    return None
''',
    )
    assert validate_sub_goal(good_list) == []

    good_dynamic_key = SubGoal(
        name="detail_set",
        what="Requested profile fields are updated.",
        verifier="code",
        reference="field and value from customer request",
        check='''def check(world, calls, reference):
    wanted = {}
    for step in reference:
        if step["tool"] == "set_detail" and "value" in step["arguments"]:
            wanted[step["arguments"].get("field")] = step["arguments"]["value"]
    made = [c for c in calls if c.name == "set_detail" and c.ok]
    for field, value in wanted.items():
        if not any((c.arguments or {}).get("field") == field and (c.arguments or {}).get("value") == value for c in made):
            return f"done wrong: {field} expected {value!r}"
    return None
''',
    )
    assert validate_sub_goal(good_dynamic_key) == []


def test_validate_sub_goal_allows_find_first_loop_with_break_or_return():
    from fi.alk.harness.catalogue import SubGoal, validate_sub_goal

    find_first_break = SubGoal(
        name="record_updated",
        what="The requested record was updated.",
        verifier="code",
        reference="record_id from caller",
        check='''def check(world, calls, reference):
    wanted = None
    for step in reference:
        if step.get("tool") == "update_record":
            wanted = step.get("arguments", {}).get("record_id")
            break
    if not wanted:
        return None
    made = [c for c in calls if c.name == "update_record" and c.ok]
    if not any((c.arguments or {}).get("record_id") == wanted for c in made):
        return f"done wrong: expected {wanted!r}"
    return None
''',
    )
    assert validate_sub_goal(find_first_break) == []

    guard_return_overwrite = SubGoal(
        name="record_updated_after_guard",
        what="The requested record was updated.",
        verifier="code",
        reference="record_id from caller",
        check='''def check(world, calls, reference):
    wanted = None
    for step in reference:
        if not step:
            return None
        if step.get("tool") == "update_record":
            wanted = step.get("arguments", {}).get("record_id")
    if not wanted:
        return None
    made = [c for c in calls if c.name == "update_record" and c.ok]
    if not any((c.arguments or {}).get("record_id") == wanted for c in made):
        return f"done wrong: expected {wanted!r}"
    return None
''',
    )
    assert bool(validate_sub_goal(guard_return_overwrite))


def test_validate_sub_goal_allows_search_query_comparison_as_guidance_only():
    from fi.alk.harness.catalogue import SubGoal, validate_sub_goal

    search_check = SubGoal(
        name="catalogue_searched",
        what="The agent searched the catalogue before acting.",
        verifier="code",
        reference="query: search terms used to find the item",
        check=_QUERY_TEXT_COMPARISON_CHECK,
    )
    assert validate_sub_goal(search_check) == []
