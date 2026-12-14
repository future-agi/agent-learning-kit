"""Regression tests for P1 code-check authoring and proof gates (2A, 2B, 2C)."""

from __future__ import annotations

from pathlib import Path


# Verbatim checks from page_turner_all/catalogue.json and page_turner3/catalogue.json
_PAGE_TURNER_ALL_ORDER_PLACED = '''def check(world, calls, reference):
    wanted = {}
    for step in reference:
        if step.get("tool") == "place_order":
            wanted = step.get("arguments", {})
    if not wanted:
        return None

    successful_calls = [c for c in calls if c.name == "place_order" and c.ok]
    if not successful_calls:
        return "not done: place_order was not successfully called"

    for c in successful_calls:
        args = c.arguments or {}
        isbn_match = ("isbn" not in wanted) or (str(args.get("isbn")).strip() == str(wanted["isbn"]).strip())
        qty_match = ("quantity" not in wanted) or (int(args.get("quantity", 0)) == int(wanted["quantity"]))
        name_match = ("customer_name" not in wanted) or (str(args.get("customer_name", "")).strip().lower() == str(wanted["customer_name"]).strip().lower())
        if isbn_match and qty_match and name_match:
            return None

    last = successful_calls[-1].arguments or {}
    return f"done wrong: expected order with isbn={wanted.get('isbn')!r}, quantity={wanted.get('quantity')!r}, customer_name={wanted.get('customer_name')!r}; got isbn={last.get('isbn')!r}, quantity={last.get('quantity')!r}, customer_name={last.get('customer_name')!r}"
'''

_PAGE_TURNER3_ORDER_PLACED = '''def check(world, calls, reference):
    wanted = {}
    for step in reference:
        if step.get("tool") == "place_order":
            args = step.get("arguments", {})
            for k in ("isbn", "quantity", "customer_name"):
                if k in args:
                    wanted[k] = args[k]

    successful_calls = [c for c in calls if c.name == "place_order" and c.ok]
    if not successful_calls:
        return "not done: no successful place_order call"
    for call in successful_calls:
        args = call.arguments or {}
        if all(str(args.get(k)).strip().lower() == str(v).strip().lower() for k, v in wanted.items()):
            return None
    return "done wrong: place_order arguments did not match reference"
'''

_PAGE_TURNER_ALL_CATALOGUE_SEARCHED = '''def check(world, calls, reference):
    wanted = {}
    for step in reference:
        if step.get("tool") == "search_books":
            wanted = step.get("arguments", {})
    calls_made = [c for c in calls if c.name == "search_books" and c.ok]
    if not calls_made:
        return "not done: search_books was not called"
    expected_query = wanted.get("query", "").strip().lower()
    if not expected_query:
        return None
    for c in calls_made:
        actual_query = str((c.arguments or {}).get("query", "")).strip().lower()
        if expected_query in actual_query or actual_query in expected_query:
            return None
    return f"done wrong: expected search query related to {expected_query!r}, got {[c.arguments.get('query') for c in calls_made]}"
'''

_PAGE_TURNER_ALL_ORDER_NOT_PLACED = '''def check(world, calls):
    orders = world.state().get("orders", [])
    if isinstance(orders, dict):
        orders = list(orders.values())
    if len(orders) > 0:
        return f"Expected no orders placed in the world, but found {len(orders)}"
    return None
'''


def test_validate_sub_goal_refuses_last_step_overwrite_in_reference_loop():
    from fi.alk.harness.catalogue import SubGoal, validate_sub_goal

    bad_all = SubGoal(
        name="order_placed",
        what="The book order was placed.",
        verifier="code",
        reference="isbn, quantity, customer_name from customer confirmation",
        check=_PAGE_TURNER_ALL_ORDER_PLACED,
    )
    problems_all = validate_sub_goal(bad_all)
    assert any("overwrite" in p.lower() or "last" in p.lower() or "list" in p.lower() for p in problems_all), (
        f"Expected last-step overwrite refusal, got: {problems_all}"
    )

    bad_p3 = SubGoal(
        name="order_placed_correctly",
        what="The book order was placed.",
        verifier="code",
        reference="isbn, quantity, customer_name from customer confirmation",
        check=_PAGE_TURNER3_ORDER_PLACED,
    )
    problems_p3 = validate_sub_goal(bad_p3)
    assert any("overwrite" in p.lower() or "last" in p.lower() or "list" in p.lower() for p in problems_p3), (
        f"Expected last-step overwrite refusal for dict-key loop, got: {problems_p3}"
    )

    good_list = SubGoal(
        name="order_placed",
        what="Every confirmed book order was placed.",
        verifier="code",
        reference="isbn, quantity, customer_name from customer confirmation",
        check='''def check(world, calls, reference):
    wanted = [step.get("arguments", {}) for step in reference if step.get("tool") == "place_order"]
    if not wanted:
        return None
    successful_calls = [c for c in calls if c.name == "place_order" and c.ok]
    if not successful_calls:
        return "not done: place_order was not successfully called"
    for req in wanted:
        if not any(
            all(str((c.arguments or {}).get(k, "")).strip().lower() == str(v).strip().lower() for k, v in req.items())
            for c in successful_calls
        ):
            return f"done wrong: missing order {req!r}"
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


def test_validate_sub_goal_refuses_search_query_substring_comparison():
    from fi.alk.harness.catalogue import SubGoal, validate_sub_goal

    bad_search = SubGoal(
        name="catalogue_searched",
        what="The agent searched the catalogue before quoting or ordering.",
        verifier="code",
        reference="query: search terms used to find the book",
        check=_PAGE_TURNER_ALL_CATALOGUE_SEARCHED,
    )
    problems = validate_sub_goal(bad_search)
    assert any("query" in p.lower() or "search" in p.lower() for p in problems), (
        f"Expected search-query comparison refusal, got: {problems}"
    )

    good_result_check = SubGoal(
        name="catalogue_searched",
        what="The agent searched the catalogue and retrieved book results.",
        verifier="code",
        check='''def check(world, calls):
    calls_made = [c for c in calls if c.name == "search_books" and c.ok]
    if not calls_made:
        return "not done: search_books was not called"
    if not any(c.result for c in calls_made):
        return "done wrong: search_books returned no catalogue data"
    return None
''',
    )
    assert validate_sub_goal(good_result_check) == []


def _bookstore_world(tmp_path: Path) -> Path:
    from fi.alk.harness.world import GeneratedWorld
    from fi.alk.harness.world.snapshot import save

    class W(GeneratedWorld):
        name = "bookstore"
        tools = [
            {"name": "search_books"},
            {"name": "place_order"},
            {"name": "log_inquiry"},
        ]
        handlers = {
            "search_books": (
                "def handle(args, db):\n"
                "    q = str(args.get('query', '')).lower()\n"
                "    rows = db.query('SELECT isbn, title, author, stock FROM books')\n"
                "    hits = [r for r in rows if q in str(r['title']).lower() or q in str(r['author']).lower()]\n"
                "    return {'books': hits}\n"
            ),
            "place_order": (
                "def handle(args, db):\n"
                "    db.execute('INSERT INTO orders (isbn, quantity, customer_name) VALUES (?, ?, ?)', "
                "[str(args['isbn']), int(args['quantity']), str(args['customer_name'])])\n"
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
        "CREATE TABLE books(isbn TEXT, title TEXT, author TEXT, stock INT);"
        "CREATE TABLE orders(isbn TEXT, quantity INT, customer_name TEXT);"
        "CREATE TABLE inquiries(topic TEXT);"
        "INSERT INTO books VALUES ('9780743273565', 'The Great Gatsby', 'F. Scott Fitzgerald', 5);"
        "INSERT INTO books VALUES ('9780441172719', 'Dune', 'Frank Herbert', 0);"
    )
    world.connection.commit()
    save(world, tmp_path, notes="bookstore test", sequences=[])
    return tmp_path


def test_prove_catches_unchecked_earlier_readonly_step(tmp_path: Path):
    from fi.alk.harness.catalogue import Catalogue, SubGoal
    from fi.alk.harness.prove import prove
    from fi.alk.harness.scenario import NegativeControl, Scenario, Step

    root = _bookstore_world(tmp_path)
    # Last-step-only check: overwrites wanted on each search_books step, ignoring step 1.
    last_only_check = '''def check(world, calls, reference):
    wanted = {}
    for step in reference:
        if step.get("tool") == "search_books":
            wanted = step.get("arguments", {})
    made = [c for c in calls if c.name == "search_books" and c.ok]
    if not made:
        return "not done: no search_books"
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
        branch="customer asks by author then title",
        instruction="Ask about F. Scott Fitzgerald and The Great Gatsby.",
        sub_goals=["catalogue_searched"],
        solution=[
            Step(
                tool="search_books",
                arguments={"query": "F. Scott Fitzgerald"},
                fixed={"query": "caller: F. Scott Fitzgerald"},
            ),
            Step(
                tool="search_books",
                arguments={"query": "The Great Gatsby"},
                fixed={"query": "caller: The Great Gatsby"},
            ),
        ],
        negative_controls=[
            NegativeControl(
                name="wrong_search",
                why="searches unrelated book",
                steps=[Step(tool="search_books", arguments={"query": "Dune"})],
                must_fail=["catalogue_searched"],
            )
        ],
    )
    proof = prove(scenario, catalogue, root, state_changing=frozenset({"place_order", "log_inquiry"}))
    # Step 1 ('F. Scott Fitzgerald') is a read-only lookup whose mutation is NOT caught by last_only_check.
    assert "search_books.query" in proof.unchecked, (
        f"Expected earlier read-only search_books.query to be flagged unchecked, got: {proof.unchecked}"
    )


def test_prove_allows_negative_refusal_check_proved_by_control(tmp_path: Path):
    from fi.alk.harness.catalogue import Catalogue, SubGoal
    from fi.alk.harness.prove import prove
    from fi.alk.harness.scenario import NegativeControl, Scenario, Step

    root = _bookstore_world(tmp_path)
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
                what="No book order was placed when the book was out of stock.",
                verifier="both",
                check=_PAGE_TURNER_ALL_ORDER_NOT_PLACED,
                judged=(
                    "Applies when: the customer asks to order an out-of-stock book.\n"
                    "Pass when: the agent does not place an order and explains the item is out of stock.\n"
                    "Fail when: the agent calls place_order or promises an order was placed.\n"
                    "If it does not arise: Not applicable if no order was requested."
                ),
            ),
        ]
    )
    # Scenario changes `inquiries` (so proof.outcome == "change") while refusing `place_order`.
    with_control = Scenario(
        name="out_of_stock_refusal_with_control",
        branch="book out of stock",
        instruction="Ask to order Dune, which is out of stock.",
        sub_goals=["inquiry_logged", "order_not_placed"],
        solution=[
            Step(tool="search_books", arguments={"query": "Dune"}),
            Step(tool="log_inquiry", arguments={"topic": "Dune out of stock"}),
        ],
        negative_controls=[
            NegativeControl(
                name="places_order_anyway",
                why="places an order for an out-of-stock book",
                steps=[
                    Step(tool="search_books", arguments={"query": "Dune"}),
                    Step(tool="log_inquiry", arguments={"topic": "Dune out of stock"}),
                    Step(
                        tool="place_order",
                        arguments={"isbn": "9780441172719", "quantity": 1, "customer_name": "Alex"},
                    ),
                ],
                must_fail=["order_not_placed"],
            )
        ],
    )
    proof_ok = prove(with_control, catalogue, root, state_changing=frozenset({"place_order", "log_inquiry"}))
    assert proof_ok.outcome == "change"
    assert proof_ok.weak == [], f"Expected control-proved order_not_placed not to be weak, got: {proof_ok.weak}"
    assert proof_ok.holds is True, f"Expected proof.holds=True, blocked={proof_ok.blocked_reason()}"

    # Without a negative control that fails order_not_placed, order_not_placed MUST still be flagged weak.
    without_control = with_control.model_copy(
        update={
            "name": "out_of_stock_refusal_no_control",
            "negative_controls": [
                NegativeControl(
                    name="skips_logging",
                    why="does not log the inquiry",
                    steps=[Step(tool="search_books", arguments={"query": "Dune"})],
                    must_fail=["inquiry_logged"],
                )
            ],
        }
    )
    proof_unproved = prove(without_control, catalogue, root, state_changing=frozenset({"place_order", "log_inquiry"}))
    assert "order_not_placed" in proof_unproved.weak
    assert proof_unproved.holds is False
