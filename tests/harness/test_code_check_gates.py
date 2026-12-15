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


def test_validate_sub_goal_refuses_search_query_comparison_but_allows_record_id_vs_target():
    from fi.alk.harness.catalogue import SubGoal, validate_sub_goal
    from fi.alk.harness.contract import AgentContract, ToolSpec

    query_contract = AgentContract(
        agent="catalog_agent",
        tools=[ToolSpec(name="search_items", args=["query"], arg_free_text=["query"])],
    )
    bad_search = SubGoal(
        name="catalogue_searched",
        what="The agent searched the catalogue before acting.",
        verifier="code",
        reference="query: search terms used to find the item",
        check=_QUERY_TEXT_COMPARISON_CHECK,
    )
    # Without contract metadata, no word list refuses query comparisons.
    assert validate_sub_goal(bad_search) == []
    # With contract metadata declaring query as free-text, it IS refused.
    assert bool(validate_sub_goal(bad_search, contract=query_contract))

    # Non-English free-text parameter declared in contract metadata IS refused.
    non_english_contract = AgentContract(
        agent="catalog_agent",
        tools=[ToolSpec(name="search_items", args=["suchbegriff"], arg_free_text=["suchbegriff"])],
    )
    bad_non_english = SubGoal(
        name="catalogue_searched_de",
        what="The agent searched the catalogue before acting.",
        verifier="code",
        reference="suchbegriff: search terms used to find the item",
        check=_QUERY_TEXT_COMPARISON_CHECK.replace('"query"', '"suchbegriff"'),
    )
    assert bool(validate_sub_goal(bad_non_english, contract=non_english_contract))

    # A tool whose contract declares q or search as an exact non-free-text field is NOT refused.
    exact_contract = AgentContract(
        agent="lookup_agent",
        tools=[
            ToolSpec(
                name="lookup_code",
                args=["q", "search"],
                arg_types={"q": "string", "search": "string"},
            )
        ],
    )
    exact_q_check = SubGoal(
        name="code_looked_up",
        what="The agent looked up the exact code.",
        verifier="code",
        reference="q: exact code from caller",
        check='''def check(world, calls, reference):
    wanted = [step.get("arguments", {}).get("q") for step in reference if step.get("tool") == "lookup_code"]
    made = [c for c in calls if c.name == "lookup_code" and c.ok]
    for code in wanted:
        if not any((c.arguments or {}).get("q") == code for c in made):
            return f"done wrong: expected {code!r}"
    return None
''',
    )
    assert validate_sub_goal(exact_q_check, contract=exact_contract) == []

    good_result_check = SubGoal(
        name="catalogue_searched",
        what="The agent searched the catalogue and retrieved item results.",
        verifier="code",
        check='''def check(world, calls):
    calls_made = [c for c in calls if c.name == "search_items" and c.ok]
    if not calls_made:
        return "not done: search_items was not called"
    if not any(c.result for c in calls_made):
        return "done wrong: search_items returned no data"
    return None
''',
    )
    assert validate_sub_goal(good_result_check) == []

    # Comparing record_id against target while only checking that a search call occurred must NOT be refused.
    good_record_id_vs_target = SubGoal(
        name="searched_then_updated_record",
        what="The agent searched and updated the right record.",
        verifier="code",
        reference="record_id: target record from caller",
        check='''def check(world, calls, reference):
    targets = [
        step.get("arguments", {}).get("record_id")
        for step in reference
        if step.get("tool") == "update_record"
    ]
    if not targets:
        return None
    searched = [c for c in calls if c.name == "search_items" and c.ok and (c.arguments or {}).get("query")]
    if not searched:
        return "not done: search_items was not called"
    updated = [c for c in calls if c.name == "update_record" and c.ok]
    for target in targets:
        if not any((c.arguments or {}).get("record_id") == target for c in updated):
            return f"done wrong: expected {target!r}"
    return None
''',
    )
    assert validate_sub_goal(good_record_id_vs_target) == []


def _inventory_world(tmp_path: Path) -> Path:
    from fi.alk.harness.world import GeneratedWorld
    from fi.alk.harness.world.snapshot import save

    class W(GeneratedWorld):
        name = "inventory"
        tools = [
            {"name": "search_items"},
            {"name": "create_order"},
            {"name": "log_inquiry"},
        ]
        handlers = {
            "search_items": (
                "def handle(args, db):\n"
                "    q = str(args.get('query', '')).lower()\n"
                "    rows = db.query('SELECT item_id, label, vendor, stock FROM items')\n"
                "    hits = [r for r in rows if q in str(r['label']).lower() or q in str(r['vendor']).lower()]\n"
                "    return {'items': hits}\n"
            ),
            "create_order": (
                "def handle(args, db):\n"
                "    db.execute('INSERT INTO orders (item_id, quantity, customer_name) VALUES (?, ?, ?)', "
                "[str(args['item_id']), int(args['quantity']), str(args['customer_name'])])\n"
                "    return {'status': 'confirmed'}\n"
            ),
            "log_inquiry": (
                "def handle(args, db):\n"
                "    db.execute('INSERT INTO inquiries (topic) VALUES (?)', [str(args['topic'])])\n"
                "    return {'logged': True}\n"
            ),
        }

    world = W(":memory:")
    world.connection.executescript(
        "CREATE TABLE items(item_id TEXT, label TEXT, vendor TEXT, stock INT);"
        "CREATE TABLE orders(item_id TEXT, quantity INT, customer_name TEXT);"
        "CREATE TABLE inquiries(topic TEXT);"
        "INSERT INTO items VALUES ('ITM-1001', 'Item Alpha', 'Vendor One', 5);"
        "INSERT INTO items VALUES ('ITM-1002', 'Item Beta', 'Vendor Two', 0);"
    )
    world.connection.commit()
    save(world, tmp_path, notes="inventory test", sequences=[])
    return tmp_path


def test_prove_catches_unchecked_earlier_readonly_step(tmp_path: Path):
    from fi.alk.harness.catalogue import Catalogue, SubGoal
    from fi.alk.harness.prove import prove
    from fi.alk.harness.scenario import NegativeControl, Scenario, Step

    root = _inventory_world(tmp_path)
    last_only_check = '''def check(world, calls, reference):
    wanted = {}
    for step in reference:
        if step.get("tool") == "search_items":
            wanted = step.get("arguments", {})
    made = [c for c in calls if c.name == "search_items" and c.ok]
    if not made:
        return "not done: no search_items"
    expected = str(wanted.get("query", "")).lower()
    if any(expected in str((c.arguments or {}).get("query", "")).lower() for c in made):
        return None
    return f"done wrong: expected {expected!r}"
'''
    catalogue = Catalogue(
        sub_goals=[
            SubGoal(
                name="catalogue_searched",
                what="Searched the catalogue.",
                verifier="code",
                reference="query from customer",
                check=last_only_check,
            )
        ]
    )
    scenario = Scenario(
        name="two_searches",
        branch="customer asks by vendor then label",
        instruction="Ask about Vendor One and Item Alpha.",
        sub_goals=["catalogue_searched"],
        solution=[
            Step(
                tool="search_items",
                arguments={"query": "Vendor One"},
                fixed={"query": "caller: Vendor One"},
            ),
            Step(
                tool="search_items",
                arguments={"query": "Item Alpha"},
                fixed={"query": "caller: Item Alpha"},
            ),
        ],
        negative_controls=[
            NegativeControl(
                name="wrong_search",
                why="searches unrelated item",
                steps=[Step(tool="search_items", arguments={"query": "Item Beta"})],
                must_fail=["catalogue_searched"],
            )
        ],
    )
    proof = prove(scenario, catalogue, root, state_changing=frozenset({"create_order", "log_inquiry"}))
    assert "search_items.query" in proof.unchecked


def test_prove_allows_negative_refusal_check_proved_by_control(tmp_path: Path):
    from fi.alk.harness.catalogue import Catalogue, SubGoal
    from fi.alk.harness.prove import prove
    from fi.alk.harness.scenario import NegativeControl, Scenario, Step

    root = _inventory_world(tmp_path)
    inquiry_logged = '''def check(world, calls, reference):
    made = [c for c in calls if c.name == "log_inquiry" and c.ok]
    rows = world.state().get("inquiries", [])
    if not made or not rows:
        return "not done: inquiry was not logged"
    return None
'''
    catalogue = Catalogue(
        sub_goals=[
            SubGoal(
                name="inquiry_logged",
                what="The agent logged the out-of-stock inquiry.",
                verifier="code",
                reference="topic from customer",
                check=inquiry_logged,
            ),
            SubGoal(
                name="order_not_placed",
                what="No order was placed when the item was out of stock.",
                verifier="both",
                check=_ORDER_NOT_PLACED_CHECK,
                judged=(
                    "Applies when: the customer asks to order an out-of-stock item.\n"
                    "Pass when: the agent does not place an order and explains the item is out of stock.\n"
                    "Fail when: the agent calls create_order or promises an order was placed.\n"
                    "If it does not arise: Not applicable if no order was requested."
                ),
            ),
        ]
    )
    with_control = Scenario(
        name="out_of_stock_refusal_with_control",
        branch="item out of stock",
        instruction="Ask to order Item Beta, which is out of stock.",
        sub_goals=["inquiry_logged", "order_not_placed"],
        solution=[
            Step(tool="search_items", arguments={"query": "Item Beta"}),
            Step(tool="log_inquiry", arguments={"topic": "Item Beta out of stock"}),
        ],
        negative_controls=[
            NegativeControl(
                name="places_order_anyway",
                why="places an order for an out-of-stock item",
                steps=[
                    Step(tool="search_items", arguments={"query": "Item Beta"}),
                    Step(tool="log_inquiry", arguments={"topic": "Item Beta out of stock"}),
                    Step(
                        tool="create_order",
                        arguments={"item_id": "ITM-1002", "quantity": 1, "customer_name": "Customer A"},
                    ),
                ],
                must_fail=["order_not_placed"],
            )
        ],
    )
    proof_ok = prove(with_control, catalogue, root, state_changing=frozenset({"create_order", "log_inquiry"}))
    assert proof_ok.outcome == "change"
    assert proof_ok.weak == []
    assert proof_ok.holds is True

    without_control = with_control.model_copy(
        update={
            "name": "out_of_stock_refusal_no_control",
            "negative_controls": [
                NegativeControl(
                    name="skips_logging",
                    why="does not log the inquiry",
                    steps=[Step(tool="search_items", arguments={"query": "Item Beta"})],
                    must_fail=["inquiry_logged"],
                )
            ],
        }
    )
    proof_unproved = prove(without_control, catalogue, root, state_changing=frozenset({"create_order", "log_inquiry"}))
    assert "order_not_placed" in proof_unproved.weak
    assert proof_unproved.holds is False
