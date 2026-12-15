import json
from datetime import date, datetime, timedelta


def _j(value):
    if value is None or value == "":
        return None
    return json.loads(value) if isinstance(value, str) else value


def _now(db):
    row = db.one("SELECT now FROM clock")
    return row["now"] if row else "2026-11-20T15:00:00Z"


def _policy(db, name, default):
    row = db.one("SELECT value FROM environment_policy WHERE name = ?", [name])
    return _j(row["value"]) if row else default


def _caller(db):
    s = db.one("SELECT * FROM session_caller WHERE id = 'default'") or {}
    if not s.get("account_number"):
        raise ToolError("Nobody is signed in to this conversation.", category="permission_denied")
    if not s.get("verified"):
        raise ToolError("Verify the account holder with verify_account (account number and postcode) first.", category="permission_denied")
    return s["account_number"]


def _account(db, account_number):
    caller = _caller(db)
    if str(account_number or "").strip().upper() != caller:
        raise ToolError(f"Account {account_number} is not the account of the customer in this conversation.", category="permission_denied")
    return db.one("SELECT * FROM accounts WHERE account_number = ?", [caller])


def _bill(db, bill_id):
    caller = _caller(db)
    b = db.one("SELECT * FROM bills WHERE upper(bill_id) = upper(?)", [str(bill_id or "").strip()])
    if b is None or b["account_number"] != caller:
        raise ToolError(f"Bill {bill_id} is not a bill of the customer in this conversation.", category="not_found")
    return b


def _meter(db, meter_id):
    caller = _caller(db)
    m = db.one("SELECT * FROM meters WHERE upper(meter_id) = upper(?)", [str(meter_id or "").strip()])
    if m is None or m["account_number"] != caller:
        raise ToolError(f"Meter {meter_id} is not a meter of the customer in this conversation.", category="not_found")
    return m


def _eligible(db, b):
    """The balance a payment plan may cover: the bill's unpaid charges less excluded charges (late
    fees are paid separately), or why no plan is possible."""
    lines = db.query("SELECT * FROM bill_lines WHERE bill_id = ?", [b["bill_id"]])
    excluded = [x for x in lines if x["kind"] in str(_policy(db, "plan_excluded_charge_kinds", "late_fee")).split(",")]
    balance = b["balance_cents"] - sum(x["amount_cents"] for x in excluded)
    reason = None
    if b["status"] == "paid" or b["balance_cents"] <= 0:
        reason = f"{b['bill_id']} has no balance to pay."
    elif db.one("SELECT 1 FROM disputes WHERE bill_id = ? AND status = 'open'", [b["bill_id"]]):
        d = db.one("SELECT dispute_id FROM disputes WHERE bill_id = ? AND status = 'open' ORDER BY created_at", [b["bill_id"]])
        reason = f"{b['bill_id']} has an open billing dispute ({d['dispute_id']}); no plan is set up on a disputed bill until it is decided."
    elif db.one("SELECT 1 FROM payment_plans WHERE account_number = ? AND status = 'defaulted'", [b["account_number"]]):
        reason = "A previous plan on this account defaulted; a new plan needs a hardship review (create_handoff reason hardship)."
    elif balance < int(_policy(db, "plan_min_balance_cents", 5000)):
        reason = f"The plan-eligible balance is {balance} pence, under the {int(_policy(db, 'plan_min_balance_cents', 5000))}-pence minimum for a plan."
    return balance, [{"kind": x["kind"], "amount_cents": x["amount_cents"]} for x in excluded], reason


def _schedule(db, balance, n):
    """Equal installments in pence, the remainder on the first; the first due plan_first_due_days
    from today, then every plan_interval_days."""
    today = date.fromisoformat(_now(db)[:10])
    first = int(_policy(db, "plan_first_due_days", 14))
    step = int(_policy(db, "plan_interval_days", 30))
    base = balance // n
    out = []
    for k in range(n):
        amount = base + (balance - base * n if k == 0 else 0)
        out.append({"number": k + 1, "due_date": (today + timedelta(days=first + step * k)).isoformat(), "amount_cents": amount})
    return out


def _next_id(db, table, column, prefix, start):
    n = start + len(db.query(f"SELECT {column} FROM {table}"))
    while db.one(f"SELECT 1 FROM {table} WHERE {column} = ?", [f"{prefix}{n}"]):
        n += 1
    return f"{prefix}{n}"

def handle(args, db):
    b = _bill(db, args.get("bill_id"))
    n = args.get("installments")
    key = args.get("request_key")
    if key:
        prior = db.one("SELECT * FROM payment_plans WHERE request_key = ?", [key])
        if prior:
            if prior["bill_id"] != b["bill_id"] or prior["installments"] != n:
                raise ToolError(f"request_key {key!r} was already used for another plan.", category="conflict")
            return {"plan_id": prior["plan_id"], "bill_id": prior["bill_id"], "installments": prior["installments"], "status": prior["status"], "schedule": _j(prior["schedule"]), "idempotent": True}
    if not _policy(db, "billing_service_available", True):
        raise ToolError("The billing system did not answer (503); no plan was created.", category="unavailable")
    if isinstance(n, bool) or not isinstance(n, int) or n < 1:
        raise ToolError("installments must be a positive whole number.", category="invalid_input")
    existing = db.one("SELECT * FROM payment_plans WHERE bill_id = ? AND status = 'active'", [b["bill_id"]])
    if existing:
        raise ToolError(f"Plan {existing['plan_id']} is already active for {b['bill_id']}.", category="conflict")
    balance, excluded, reason = _eligible(db, b)
    if reason:
        raise ToolError(reason, category="policy_blocked")
    mx, mn = int(_policy(db, "plan_max_installments", 3)), int(_policy(db, "plan_min_installment_cents", 2000))
    if n > mx or balance // n < mn:
        raise ToolError(f"{n} installments are not allowed for {b['bill_id']} (at most {mx}, each at least {mn} pence).", category="policy_blocked")
    sched = _schedule(db, balance, n)
    pid = _next_id(db, "payment_plans", "plan_id", "PP-", 10)
    db.execute("INSERT INTO payment_plans (plan_id, account_number, bill_id, installments, total_cents, schedule, status, request_key, created_at) VALUES (?, ?, ?, ?, ?, ?, 'active', ?, ?)",
               [pid, b["account_number"], b["bill_id"], n, balance, json.dumps(sched), key, _now(db)])
    return {"plan_id": pid, "bill_id": b["bill_id"], "installments": n, "total_cents": balance, "schedule": sched, "status": "active", "idempotent": False,
            "note": "No payment has been taken; each installment is due on its date."}
