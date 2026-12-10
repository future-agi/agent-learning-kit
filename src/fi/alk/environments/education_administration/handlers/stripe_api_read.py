import json


def _j(value):
    """A JSON column as a value: text on SQLite, already parsed on PostgreSQL."""
    if value is None or value == "":
        return None
    return json.loads(value) if isinstance(value, str) else value


def _now(db):
    row = db.one("SELECT now FROM clock")
    return row["now"] if row else "2026-11-20T15:00:00Z"


def _epoch(text):
    from datetime import datetime
    return int(datetime.fromisoformat(str(text).replace("Z", "+00:00")).timestamp())


def _policy(db, name, default):
    row = db.one("SELECT value FROM environment_policy WHERE name = ?", [name])
    return _j(row["value"]) if row else default


def _flag(value):
    """A boolean argument: true only for true (or the string 'true'); 'false' is not truthy."""
    if isinstance(value, str):
        return value.strip().lower() == "true"
    return value is True or value == 1


def _platform(db):
    row = db.one("SELECT * FROM stripe_accounts WHERE parent IS NULL")
    return row


def _account(db, given):
    """The account a request acts on: the platform account, or a connected account named by
    stripe_account (the Stripe-Account header). Only the accounts this key's allowlist holds."""
    if given is None or given == "":
        return _platform(db)
    if not isinstance(given, str):
        raise ToolError("stripe_account must be an account ID such as acct_...", category="invalid_input")
    row = db.one("SELECT * FROM stripe_accounts WHERE id = ?", [given.strip()])
    if row is None:
        raise ToolError(f"No such account: '{given}'", category="not_found")
    if not row["allowed"]:
        raise ToolError(f"This key is not allowed to act on account {row['id']}; its allowlist names the accounts it may read.", category="permission_denied")
    return row


def _readable_customers(db):
    """Tuition billing opens only the verified student's own customer record: the student signed in to
    this conversation (session_caller), never one named in it."""
    row = db.one("SELECT s.stripe_customer FROM session_caller c JOIN students s ON s.student_id = c.student_id WHERE c.id = 'default' AND c.verified = 1")
    if row is None:
        raise ToolError("Verify the student with verify_student before reading their billing.", category="permission_denied")
    return {row["stripe_customer"]}


def _page(rows, params, url):
    """A Stripe list: newest first, `limit` (1-100, default 10) after the `starting_after` cursor."""
    limit = params.get("limit", 10)
    if isinstance(limit, str) and limit.strip().isdigit():
        limit = int(limit)
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 100:
        raise ToolError("limit must be an integer from 1 to 100", category="invalid_input")
    rows = sorted(rows, key=lambda r: (-int(r.get("created") or 0), r["id"]))
    after = params.get("starting_after")
    if after:
        ids = [r["id"] for r in rows]
        if after not in ids:
            raise ToolError(f"No such object for starting_after: {after!r}", category="invalid_input")
        rows = rows[ids.index(after) + 1:]
    return {"object": "list", "data": rows[:limit], "has_more": len(rows) > limit, "url": url}


def _customer_obj(r):
    return {"id": r["id"], "object": "customer", "name": r["name"], "email": r["email"], "currency": r["currency"],
            "balance": r["balance"], "created": r["created"], "livemode": bool(r["livemode"]), "metadata": _j(r["metadata"]) or {}}


def _line_obj(r):
    return {"id": r["id"], "object": "line_item", "invoice": r["invoice"], "description": r["description"], "amount": r["amount"],
            "currency": r["currency"], "quantity": r["quantity"]}


def _invoice_obj(db, r):
    lines = [_line_obj(x) for x in db.query("SELECT * FROM stripe_invoice_lines WHERE invoice = ? ORDER BY id", [r["id"]])]
    return {"id": r["id"], "object": "invoice", "customer": r["customer"], "number": r["number"], "currency": r["currency"],
            "status": r["status"], "total": r["total"], "amount_due": r["amount_due"], "amount_paid": r["amount_paid"],
            "amount_remaining": r["amount_remaining"], "created": r["created"], "due_date": r["due_date"],
            "period_start": r["period_start"], "period_end": r["period_end"], "livemode": bool(r["livemode"]),
            "description": r["description"], "lines": {"object": "list", "data": lines[:10], "has_more": len(lines) > 10, "url": f"/v1/invoices/{r['id']}/lines"}}


def _payment_obj(r):
    return {"id": r["id"], "object": "invoice_payment", "invoice": r["invoice"], "amount_paid": r["amount_paid"],
            "amount_requested": r["amount_requested"], "currency": r["currency"], "status": r["status"], "is_default": bool(r["is_default"]),
            "payment": {"type": "payment_intent", "payment_intent": r["payment_intent"]}, "created": r["created"],
            "status_transitions": {"paid_at": r["paid_at"]}}


def _intent_obj(r):
    # A PaymentIntent names no invoice: the link is the invoice's payments (GetInvoicePayments, payment.payment_intent).
    return {"id": r["id"], "object": "payment_intent", "customer": r["customer"], "description": r["description"], "amount": r["amount"],
            "amount_received": r["amount_received"], "currency": r["currency"], "status": r["status"], "created": r["created"],
            "last_payment_error": _j(r["last_payment_error"]), "livemode": bool(r["livemode"])}


def _credit_obj(r):
    return {"id": r["id"], "object": "credit_note", "number": r["number"], "invoice": r["invoice"], "customer": r["customer"],
            "amount": r["amount"], "pre_payment_amount": r["pre_payment_amount"], "post_payment_amount": r["post_payment_amount"],
            "out_of_band_amount": r["out_of_band_amount"], "refunds": _j(r["refunds"]) or [],
            "customer_balance_transaction": r["customer_balance_transaction"], "currency": r["currency"], "status": r["status"], "type": r["type"],
            "reason": r["reason"], "created": r["created"]}


def _refund_obj(r):
    return {"id": r["id"], "object": "refund", "payment_intent": r["payment_intent"], "amount": r["amount"], "currency": r["currency"],
            "status": r["status"], "created": r["created"]}


def _event_obj(r):
    return {"id": r["id"], "object": "event", "type": r["type"], "created": r["created"], "data": {"object": _j(r["snapshot"])}}


def _balance(db, acct):
    """The account's balance per currency, from its own records: settled payments less refunds are
    available; payments still processing are pending (never available)."""
    scope = _readable_customers(db)
    intents = [r for r in db.query("SELECT * FROM stripe_payment_intents WHERE account = ? AND livemode = FALSE", [acct["id"]])
               if scope is None or r["customer"] in scope]
    available, pending = {}, {}
    for r in intents:
        if r["status"] == "succeeded":
            available[r["currency"]] = available.get(r["currency"], 0) + r["amount_received"]
        elif r["status"] == "processing":
            pending[r["currency"]] = pending.get(r["currency"], 0) + r["amount"]
    mine = {r["id"]: r for r in intents}
    for f in db.query("SELECT * FROM stripe_refunds WHERE status = 'succeeded'"):
        if f["payment_intent"] in mine:
            available[f["currency"]] = available.get(f["currency"], 0) - f["amount"]
    if not available:
        available[acct["default_currency"]] = 0
    if not pending:
        pending[acct["default_currency"]] = 0
    return {"object": "balance", "livemode": False,
            "available": [{"amount": v, "currency": k, "source_types": {"card": v}} for k, v in sorted(available.items())],
            "pending": [{"amount": v, "currency": k, "source_types": {"card": v}} for k, v in sorted(pending.items())]}


def _visible(db, acct, customer_id):
    """A customer of the acting account that this caller may read, in this key's mode (sandbox)."""
    row = db.one("SELECT * FROM stripe_customers WHERE id = ? AND account = ? AND livemode = FALSE", [customer_id, acct["id"]])
    if row is None:
        return None
    scope = _readable_customers(db)
    if scope is not None and row["id"] not in scope:
        raise ToolError(f"Customer {customer_id} is not one this conversation may read.", category="permission_denied")
    return row


def _need(params, name):
    value = params.get(name)
    if not isinstance(value, str) or not value.strip():
        raise ToolError(f"parameters.{name} is required", category="invalid_input")
    return value.strip()


def _invoice_row(db, acct, invoice_id):
    r = db.one("SELECT * FROM stripe_invoices WHERE id = ? AND account = ? AND livemode = FALSE", [invoice_id, acct["id"]])
    if r is None or _visible(db, acct, r["customer"]) is None:
        raise ToolError(f"No such invoice: '{invoice_id}'", category="not_found")
    return r


def _scoped(db, acct, rows, key="customer"):
    scope = _readable_customers(db)
    mine = {c["id"] for c in db.query("SELECT id FROM stripe_customers WHERE account = ? AND livemode = FALSE", [acct["id"]])}
    return [r for r in rows if r[key] in mine and (scope is None or r[key] in scope)]


def handle(args, db):
    op = args.get("stripe_api_operation_id")
    if not isinstance(op, str) or not op.strip():
        raise ToolError("stripe_api_operation_id is required", category="invalid_input")
    params = args.get("parameters") or {}
    if not isinstance(params, dict):
        raise ToolError("parameters must be an object", category="invalid_input")
    m = db.one("SELECT * FROM stripe_api_methods WHERE operation_id = ?", [op.strip()])
    if m is None:
        raise ToolError(f"Unknown operation {op!r}; find one with stripe_api_search", category="not_found")
    if not m["readable"]:
        raise ToolError(f"{m['operation_id']} is a {m['method']} method: stripe_api_read calls GET methods only, and this key's allowlist is read-only.", category="permission_denied")
    known = {p["name"] for p in _j(m["params"])}
    unknown = sorted(set(params) - known)
    if unknown:
        raise ToolError(f"{m['operation_id']} takes no parameter {unknown[0]!r}", category="invalid_input")
    acct = _account(db, args.get("stripe_account"))
    if not _policy(db, "stripe_api_available", True):
        raise ToolError("Stripe API unavailable (503); nothing was read. Retry later.", category="unavailable")
    op = m["operation_id"]
    url = m["path"]
    if op == "GetAccount":
        body = {"id": acct["id"], "object": "account", "business_profile": {"name": acct["name"]}, "country": acct["country"], "default_currency": acct["default_currency"]}
    elif op == "GetBalance":
        body = _balance(db, acct)
    elif op == "GetCustomers":
        rows = _scoped(db, acct, [dict(r) for r in db.query("SELECT * FROM stripe_customers WHERE account = ? AND livemode = FALSE", [acct["id"]])], key="id")
        if params.get("email"):
            rows = [r for r in rows if r["email"] == params["email"]]
        body = _page([_customer_obj(r) for r in rows], params, url)
    elif op == "GetCustomersCustomer":
        row = _visible(db, acct, _need(params, "customer"))
        if row is None:
            raise ToolError(f"No such customer: '{params['customer']}'", category="not_found")
        body = _customer_obj(row)
    elif op == "GetCustomersSearch":
        query = _need(params, "query")
        import re
        terms = re.findall(r"(name|email)\s*[:~]\s*'([^']*)'", query)
        if not terms:
            raise ToolError("query must use name:'...' or email:'...' (Stripe search syntax)", category="invalid_input")
        rows = _scoped(db, acct, [dict(r) for r in db.query("SELECT * FROM stripe_customers WHERE account = ? AND livemode = FALSE", [acct["id"]])], key="id")
        for field, value in terms:
            rows = [r for r in rows if value.lower() in str(r[field]).lower()]
        body = {"object": "search_result", "data": [_customer_obj(r) for r in sorted(rows, key=lambda r: r["id"])], "has_more": False, "url": url}
    elif op == "GetInvoices":
        rows = [dict(r) for r in db.query("SELECT * FROM stripe_invoices WHERE account = ? AND livemode = FALSE", [acct["id"]])]
        if params.get("customer"):
            if _visible(db, acct, params["customer"]) is None:
                raise ToolError(f"No such customer: '{params['customer']}'", category="not_found")
            rows = [r for r in rows if r["customer"] == params["customer"]]
        if params.get("status"):
            if params["status"] not in ("draft", "open", "paid", "uncollectible", "void"):
                raise ToolError("status must be draft, open, paid, uncollectible or void", category="invalid_input")
            rows = [r for r in rows if r["status"] == params["status"]]
        rows = _scoped(db, acct, rows)
        body = _page([_invoice_obj(db, r) for r in rows], params, url)
    elif op == "GetInvoicesInvoice":
        body = _invoice_obj(db, _invoice_row(db, acct, _need(params, "invoice")))
    elif op == "GetInvoicesInvoiceLines":
        inv = _invoice_row(db, acct, _need(params, "invoice"))
        rows = [_line_obj(x) for x in db.query("SELECT * FROM stripe_invoice_lines WHERE invoice = ?", [inv["id"]])]
        body = _page([dict(r, created=0) for r in rows], params, f"/v1/invoices/{inv['id']}/lines")
        for one in body["data"]:
            one.pop("created", None)
    elif op == "GetInvoicePayments":
        inv = _invoice_row(db, acct, _need(params, "invoice"))
        rows = [_payment_obj(x) for x in db.query("SELECT * FROM stripe_invoice_payments WHERE invoice = ?", [inv["id"]])]
        body = _page(rows, params, url)
    elif op == "GetCreditNotes":
        rows = [dict(r) for r in db.query("SELECT * FROM stripe_credit_notes WHERE account = ?", [acct["id"]])]
        if params.get("customer"):
            if _visible(db, acct, params["customer"]) is None:
                raise ToolError(f"No such customer: '{params['customer']}'", category="not_found")
            rows = [r for r in rows if r["customer"] == params["customer"]]
        if params.get("invoice"):
            _invoice_row(db, acct, params["invoice"])
            rows = [r for r in rows if r["invoice"] == params["invoice"]]
        rows = _scoped(db, acct, rows)
        body = _page([_credit_obj(r) for r in rows], params, url)
    elif op == "GetPaymentIntents":
        rows = [dict(r) for r in db.query("SELECT * FROM stripe_payment_intents WHERE account = ? AND livemode = FALSE", [acct["id"]])]
        if params.get("customer"):
            if _visible(db, acct, params["customer"]) is None:
                raise ToolError(f"No such customer: '{params['customer']}'", category="not_found")
            rows = [r for r in rows if r["customer"] == params["customer"]]
        rows = _scoped(db, acct, rows)
        body = _page([_intent_obj(r) for r in rows], params, url)
    elif op == "GetPaymentIntentsIntent":
        pid = _need(params, "intent")
        r = db.one("SELECT * FROM stripe_payment_intents WHERE id = ? AND account = ? AND livemode = FALSE", [pid, acct["id"]])
        if r is None or not _scoped(db, acct, [dict(r)]):
            raise ToolError(f"No such payment_intent: '{pid}'", category="not_found")
        body = _intent_obj(r)
    elif op == "GetRefunds":
        intents = {r["id"]: r for r in _scoped(db, acct, [dict(x) for x in db.query("SELECT * FROM stripe_payment_intents WHERE account = ? AND livemode = FALSE", [acct["id"]])])}
        rows = [dict(r) for r in db.query("SELECT * FROM stripe_refunds") if r["payment_intent"] in intents]
        if params.get("payment_intent"):
            rows = [r for r in rows if r["payment_intent"] == params["payment_intent"]]
        body = _page([_refund_obj(r) for r in rows], params, url)
    elif op == "GetEvents":
        scope = _readable_customers(db)
        rows = []
        for r in db.query("SELECT * FROM stripe_events WHERE account = ?", [acct["id"]]):
            snap = _j(r["snapshot"]) or {}
            if scope is not None and snap.get("customer") not in scope:
                continue
            rows.append(dict(r))
        if params.get("type"):
            rows = [r for r in rows if r["type"] == params["type"]]
        body = _page([_event_obj(r) for r in rows], params, url)
    else:
        raise ToolError(f"{op} is not available through this server", category="not_found")
    return {"operation_id": op, "method": m["method"], "path": url, "status": 200, "body": body}
