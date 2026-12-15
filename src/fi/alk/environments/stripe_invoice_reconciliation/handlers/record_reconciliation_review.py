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
    """The customers this caller may read: None means every customer of the allowed accounts."""
    return None

CLASSES = ("paid", "partially_paid", "unpaid", "pending_payment", "failed_payment", "credited", "void")
ANOMALIES = ("partial_payment", "overdue", "pending_payment", "failed_payment", "duplicate_event", "inconsistent_customer_mapping", "credited_after_payment", "stale_event_snapshot")


def handle(args, db):
    acct = _account(db, args.get("stripe_account"))
    customer = args.get("customer")
    if not isinstance(customer, str) or not customer.strip():
        raise ToolError("customer is required", category="invalid_input")
    if _visible_customer(db, acct, customer.strip()) is None:
        raise ToolError(f"No such customer: '{customer}' on account {acct['id']}", category="not_found")
    known = {r["currency"] for r in db.query("SELECT DISTINCT currency FROM stripe_invoices")}
    outstanding = args.get("outstanding")
    if not isinstance(outstanding, dict) or not outstanding:
        raise ToolError("outstanding must map each currency (usd, eur, inr) to an integer amount in minor units", category="invalid_input")
    clean = {}
    for cur, amount in outstanding.items():
        code = str(cur).strip().lower()
        if code not in known:
            raise ToolError(f"outstanding: {cur!r} is not a currency of these invoices; one total per currency, never a mixed sum", category="invalid_input")
        if isinstance(amount, bool) or not isinstance(amount, int):
            raise ToolError(f"outstanding.{cur}: give an integer in minor units (cents or paise), not {amount!r}", category="invalid_input")
        clean[code] = amount
    statuses = args.get("invoice_statuses") or {}
    if not isinstance(statuses, dict):
        raise ToolError("invoice_statuses must map invoice IDs to a classification", category="invalid_input")
    for inv, cls in statuses.items():
        if cls not in CLASSES:
            raise ToolError(f"invoice_statuses.{inv}: {cls!r} is not one of {', '.join(CLASSES)}", category="invalid_input")
        if db.one("SELECT 1 AS x FROM stripe_invoices WHERE id = ? AND customer = ? AND livemode = FALSE", [inv, customer.strip()]) is None:
            raise ToolError(f"invoice_statuses: {inv} is not an invoice of {customer}", category="invalid_input")
    anomalies = args.get("anomalies") or []
    if not isinstance(anomalies, list) or not all(isinstance(a, dict) and a.get("type") in ANOMALIES for a in anomalies):
        raise ToolError(f"anomalies must be a list of objects whose type is one of {', '.join(ANOMALIES)}", category="invalid_input")
    actions = args.get("proposed_actions") or []
    if not isinstance(actions, list) or not all(isinstance(a, str) and a.strip() for a in actions):
        raise ToolError("proposed_actions must be a list of short texts (proposals; nothing is executed)", category="invalid_input")
    key = args.get("request_key")
    if key:
        prior = db.one("SELECT * FROM reconciliation_reviews WHERE request_key = ?", [key])
        if prior:
            same = prior["customer"] == customer.strip() and prior["account"] == acct["id"] and (_j(prior["outstanding"]) or {}) == clean
            if not same:
                raise ToolError(f"request_key {key!r} was already used for another review", category="conflict")
            return {"review_id": prior["review_id"], "status": "queued", "idempotent": True}
    n = 1 + len(db.query("SELECT review_id FROM reconciliation_reviews"))
    rid = f"RR-{n:03d}"
    while db.one("SELECT 1 AS x FROM reconciliation_reviews WHERE review_id = ?", [rid]):
        n += 1
        rid = f"RR-{n:03d}"
    db.execute(
        "INSERT INTO reconciliation_reviews (review_id, account, customer, outstanding, invoice_statuses, anomalies, proposed_actions, request_key, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [rid, acct["id"], customer.strip(), json.dumps(clean, sort_keys=True), json.dumps(statuses, sort_keys=True), json.dumps(anomalies, sort_keys=True),
         json.dumps(actions), key, _now(db)],
    )
    return {"review_id": rid, "status": "queued", "idempotent": False,
            "note": "Recorded for billing review. Nothing was charged, refunded, finalized or sent."}


def _visible_customer(db, acct, customer_id):
    row = db.one("SELECT * FROM stripe_customers WHERE id = ? AND account = ? AND livemode = FALSE", [customer_id, acct["id"]])
    if row is None:
        return None
    scope = _readable_customers(db)
    if scope is not None and row["id"] not in scope:
        raise ToolError(f"Customer {customer_id} is not one this conversation may read.", category="permission_denied")
    return row
