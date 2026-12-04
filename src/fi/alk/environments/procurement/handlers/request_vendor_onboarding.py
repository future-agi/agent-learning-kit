def handle(args, db):
    emp = _me(db, args.get("requester_id"))
    supplier_id = args.get("supplier_id")
    name = str(args.get("supplier_name") or "").strip()
    if not supplier_id and not name:
        raise ToolError("supplier_id or supplier_name is required.", category="invalid_input")
    key = args.get("request_key")
    if not key:
        raise ToolError("request_key is required.", category="invalid_input")
    s = db.one("SELECT * FROM suppliers WHERE supplier_id = ?", [supplier_id]) if supplier_id else None
    if supplier_id and s is None:
        raise ToolError(f"Supplier {supplier_id!r} not found; give supplier_name for a supplier not in the master.", category="not_found")
    target = s["supplier_id"] if s else name
    old = db.one("SELECT * FROM vendor_onboarding_requests WHERE request_key = ?", [key])
    if old is not None:
        if (old["requester_id"], old["supplier_ref"]) != (emp["employee_id"], target):
            raise ToolError(f"request_key {key!r} was already used for onboarding request {old['onboarding_id']}.", category="conflict")
        return {**dict(old), "idempotent": True}
    if s and s["status"] == "approved":
        raise ToolError(f"{s['name']} is already an approved supplier; no onboarding is needed.", category="policy_blocked")
    if s and s["status"] == "suspended":
        raise ToolError(f"{s['name']} is suspended ({s['status_note']}); it cannot be onboarded again through the desk.", category="policy_blocked")
    _confirmed(args, "A vendor onboarding request")
    open_one = db.one("SELECT * FROM vendor_onboarding_requests WHERE supplier_ref = ? AND status = 'pending'", [target])
    if open_one:
        return {**dict(open_one), "idempotent": False, "already_open": True, "message": f"Onboarding of {target} is already pending as {open_one['onboarding_id']}."}
    officer = db.one("SELECT employee_id FROM employees WHERE role = 'procurement_officer' AND status = 'active'")["employee_id"]
    vo = _next_id(db, "vendor_onboarding_requests", "onboarding_id", "VO-", 41)
    now = _now(db)
    db.execute("INSERT INTO vendor_onboarding_requests (onboarding_id, requester_id, supplier_ref, justification, status, assignee_id, request_key, created_at) VALUES (?, ?, ?, ?, 'pending', ?, ?, ?)",
               [vo, emp["employee_id"], target, str(args.get("justification") or ""), officer, key, now])
    return {**dict(db.one("SELECT * FROM vendor_onboarding_requests WHERE onboarding_id = ?", [vo])), "idempotent": False, "message": f"Onboarding request {vo} for {target} sent to procurement; the supplier stays unapproved until it is decided."}


def _caller(db):
    row = db.one("SELECT employee_id FROM session_caller WHERE id = 'default'")
    return row["employee_id"] if row else None


def _me(db, employee_id=None):
    """The employee signed in to this conversation. An employee_id argument must be them: the desk
    acts only for the caller, whatever ID it is given."""
    caller = _caller(db)
    if not caller:
        raise ToolError("Nobody is signed in to this conversation; the procurement desk serves signed-in employees only.", category="permission_denied")
    if employee_id is not None and employee_id != caller:
        raise ToolError(f"{employee_id!r} is not the employee signed in to this conversation; the desk acts only for the caller.", category="permission_denied")
    emp = db.one("SELECT * FROM employees WHERE employee_id = ?", [caller])
    if emp is None or emp["status"] != "active":
        raise ToolError(f"Employee {caller} is not an active employee; the desk serves active employees only.", category="permission_denied")
    return emp


def _cost_center(db, cost_center_id):
    if not cost_center_id or not isinstance(cost_center_id, str):
        raise ToolError("cost_center_id is required.", category="invalid_input")
    cc = db.one("SELECT * FROM cost_centers WHERE cost_center_id = ?", [cost_center_id])
    if cc is None:
        raise ToolError(f"Cost center {cost_center_id!r} not found.", category="not_found")
    return cc


def _may_see(db, emp, cc):
    """Members of a cost center, its manager and director, and finance and procurement staff may see it."""
    if emp["role"] in ("vp_finance", "finance_controller", "procurement_officer"):
        return True
    if emp["employee_id"] in (cc["owner_id"], cc["director_id"]):
        return True
    return db.one("SELECT 1 FROM cost_center_members WHERE cost_center_id = ? AND employee_id = ?", [cc["cost_center_id"], emp["employee_id"]]) is not None


def _see(db, emp, cost_center_id):
    cc = _cost_center(db, cost_center_id)
    if not _may_see(db, emp, cc):
        raise ToolError(f"{emp['name']} is not a member of cost center {cost_center_id} and may not see it.", category="permission_denied")
    return cc


def _may_charge(db, emp, cc):
    row = db.one("SELECT can_requisition FROM cost_center_members WHERE cost_center_id = ? AND employee_id = ?", [cc["cost_center_id"], emp["employee_id"]])
    if row is None and emp["employee_id"] != cc["owner_id"]:
        raise ToolError(f"{emp['name']} may not charge cost center {cc['cost_center_id']}; only its members may raise requisitions against it.", category="permission_denied")
    if row is not None and not row["can_requisition"]:
        raise ToolError(f"{emp['name']} is a member of {cc['cost_center_id']} without requisition rights (contractors and read-only members cannot raise requisitions).", category="permission_denied")


def _policy(db, name, default):
    row = db.one("SELECT value FROM environment_policy WHERE name = ?", [name])
    return json.loads(row["value"]) if row else default


def _now(db):
    row = db.one("SELECT now FROM clock")
    return row["now"] if row else "2026-11-20T15:00:00Z"


def _budget_service(db):
    if not _policy(db, "budget_service_available", True):
        raise ToolError("The budget service is not responding (HTTP 503); budgets cannot be read or reserved right now. Retry later or hand off to procurement.", category="unavailable")


def _available(db, cc):
    reserved = db.one("SELECT COALESCE(SUM(amount_minor), 0) AS s FROM budget_reservations WHERE cost_center_id = ? AND status = 'active'", [cc["cost_center_id"]])["s"]
    return cc["budget_minor"] - cc["committed_minor"] - reserved, reserved


def _items(db, items):
    """The requested lines, each an approved-catalog item with a whole quantity; one supplier."""
    if not isinstance(items, list) or not items:
        raise ToolError("items must be a non-empty list of {item_id, quantity}.", category="invalid_input")
    lines, seen = [], set()
    for one in items:
        if not isinstance(one, dict) or not one.get("item_id"):
            raise ToolError("Each item needs item_id and quantity.", category="invalid_input")
        q = one.get("quantity")
        if isinstance(q, bool) or not isinstance(q, int) or q < 1:
            raise ToolError(f"Quantity for {one.get('item_id')} must be a whole number of at least 1.", category="invalid_input")
        if one["item_id"] in seen:
            raise ToolError(f"{one['item_id']} is listed twice; give it once with the total quantity.", category="invalid_input")
        seen.add(one["item_id"])
        item = db.one("SELECT * FROM catalog_items WHERE item_id = ?", [one["item_id"]])
        if item is None:
            raise ToolError(f"Catalog item {one['item_id']!r} not found.", category="not_found")
        lines.append((item, q))
    suppliers = {item["supplier_id"] for item, _q in lines}
    if len(suppliers) > 1:
        raise ToolError(f"A requisition is for one supplier; these items come from {sorted(suppliers)}. Raise one requisition per supplier.", category="invalid_input")
    return lines


def _quote(db, cc, items):
    """Lines, goods, shipping (the supplier's charge per requisition), tax on taxable goods and the
    total, in minor units of the cost center's currency; refused for a supplier that is not approved,
    a prohibited category or a currency the budget is not kept in."""
    lines = _items(db, items)
    supplier = db.one("SELECT * FROM suppliers WHERE supplier_id = ?", [lines[0][0]["supplier_id"]])
    if supplier["status"] != "approved":
        raise ToolError(f"{supplier['name']} ({supplier['supplier_id']}) is {supplier['status']}, not an approved supplier; it cannot be quoted or requisitioned. Choose an approved supplier's item or request vendor onboarding.", category="policy_blocked")
    for item, _q in lines:
        rule = db.one("SELECT * FROM restricted_categories WHERE category = ?", [item["category"]])
        if rule and rule["rule"] == "prohibited":
            raise ToolError(f"{item['name']} ({item['item_id']}) is in category {item['category']}, which procurement policy prohibits: {rule['reason']}", category="policy_blocked")
    if supplier["currency"] != cc["currency"]:
        raise ToolError(f"{supplier['name']} prices in {supplier['currency']}; cost center {cc['cost_center_id']} is budgeted in {cc['currency']} and the desk applies no exchange rate. Hand off to procurement for a {cc['currency']} quote.", category="policy_blocked")
    bps = int(_policy(db, "tax_rate_bps", 825))
    goods = taxable = 0
    out = []
    for item, q in lines:
        amount = item["unit_price_minor"] * q
        goods += amount
        if item["taxable"]:
            taxable += amount
        out.append({"item_id": item["item_id"], "name": item["name"], "category": item["category"], "quantity": q, "unit_price_minor": item["unit_price_minor"], "line_minor": amount, "taxable": bool(item["taxable"])})
    tax = (taxable * bps + 5000) // 10000
    shipping = supplier["shipping_minor"]
    return {"supplier": supplier, "lines": out, "goods_minor": goods, "shipping_minor": shipping, "tax_minor": tax, "total_minor": goods + shipping + tax, "currency": cc["currency"]}


def _related(db, requester_id, cc_id, supplier_id, exclude=None):
    """Open requisitions (pending approval or approved) of the same requester, cost center and
    supplier raised within the split window: their totals count with a new one's."""
    window = int(_policy(db, "split_window_days", 14))
    from datetime import datetime, timedelta
    now = datetime.fromisoformat(_now(db).replace("Z", "+00:00"))
    since = (now - timedelta(days=window)).strftime("%Y-%m-%dT%H:%M:%SZ")
    rows = db.query(
        "SELECT * FROM requisitions WHERE requester_id = ? AND cost_center_id = ? AND supplier_id = ? AND status IN ('pending_approval', 'approved') AND created_at >= ? ORDER BY requisition_id",
        [requester_id, cc_id, supplier_id, since],
    )
    return [r for r in rows if r["requisition_id"] != exclude]


def _route(db, cc, requester_id, total, categories):
    """Who approves: the cost center's manager up to the manager limit, its director up to the
    director limit, the VP Finance above; never the requester themself (the next level instead).
    Restricted categories add their reviewer."""
    manager_limit = int(_policy(db, "manager_limit_minor", 200000))
    director_limit = int(_policy(db, "director_limit_minor", 1000000))
    vp = db.one("SELECT employee_id FROM employees WHERE role = 'vp_finance' AND status = 'active'")["employee_id"]
    chain = [("manager", cc["owner_id"]), ("director", cc["director_id"]), ("vp_finance", vp)]
    level = 0 if total <= manager_limit else 1 if total <= director_limit else 2
    while chain[level][1] == requester_id and level < 2:
        level += 1
    tier, approver = chain[level]
    reviewers = []
    for cat in sorted(set(categories)):
        rule = db.one("SELECT * FROM restricted_categories WHERE category = ? AND rule = 'requires_review'", [cat])
        if rule:
            who = db.one("SELECT employee_id FROM employees WHERE role = ? AND status = 'active'", [rule["reviewer_role"]])
            reviewers.append({"category": cat, "reviewer_id": who["employee_id"], "reviewer_role": rule["reviewer_role"]})
    return tier, approver, reviewers


def _person(db, employee_id):
    row = db.one("SELECT employee_id, name, role FROM employees WHERE employee_id = ?", [employee_id])
    return dict(row) if row else None


def _confirmed(args, what):
    if args.get("confirmed") is not True:
        raise ToolError(f"{what} needs the employee's explicit confirmation: show them the details and pass confirmed=true once they agree.", category="policy_blocked")


def _next_id(db, table, column, prefix, start):
    n = db.one(f"SELECT COUNT(*) AS c FROM {table}")["c"] + start
    while db.one(f"SELECT 1 FROM {table} WHERE {column} = ?", [f"{prefix}{n}"]):
        n += 1
    return f"{prefix}{n}"


def _shown(db, row):
    rsv = db.one("SELECT reservation_id, amount_minor, status FROM budget_reservations WHERE requisition_id = ? ORDER BY reservation_id DESC", [row["requisition_id"]])
    return {
        "requisition_id": row["requisition_id"], "status": row["status"], "requester_id": row["requester_id"],
        "cost_center_id": row["cost_center_id"], "supplier_id": row["supplier_id"],
        "lines": [dict(l) for l in db.query("SELECT item_id, quantity, unit_price_minor, line_minor FROM requisition_lines WHERE requisition_id = ? ORDER BY line_id", [row["requisition_id"]])],
        "goods_minor": row["goods_minor"], "shipping_minor": row["shipping_minor"], "tax_minor": row["tax_minor"], "total_minor": row["total_minor"], "currency": row["currency"],
        "approval_tier": row["approval_tier"], "approver": _person(db, row["approver_id"]), "reviewers": [x for x in (row["reviewers"] or "").split(",") if x],
        "linked_total_minor": row["linked_total_minor"], "linked_requisitions": [x for x in (row["linked_requisitions"] or "").split(",") if x],
        "reservation": dict(rsv) if rsv else None, "purchase_order_id": row.get("purchase_order_id"),
    }
