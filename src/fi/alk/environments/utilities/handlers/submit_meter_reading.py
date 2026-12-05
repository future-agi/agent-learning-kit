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
    m = _meter(db, args.get("meter_id"))
    value = args.get("reading_value")
    read_date = str(args.get("read_date") or "")
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ToolError("reading_value must be a whole number of units.", category="invalid_input")
    try:
        d = date.fromisoformat(read_date)
    except ValueError:
        raise ToolError("read_date must be a date (YYYY-MM-DD).", category="invalid_input")
    if d.isoformat() > _now(db)[:10]:
        raise ToolError("A reading cannot be dated in the future.", category="invalid_input")
    last = db.one("SELECT * FROM meter_readings WHERE meter_id = ? AND kind = 'actual' ORDER BY read_date DESC", [m["meter_id"]])
    if last and value < last["value"]:
        raise ToolError(f"{value} is lower than the last actual reading ({last['value']} on {last['read_date']}); check the digits.", category="policy_blocked")
    sid = _next_id(db, "reading_submissions", "submission_id", "SUB-", 300)
    db.execute("INSERT INTO reading_submissions (submission_id, meter_id, value, read_date, status, submitted_at) VALUES (?, ?, ?, ?, 'pending_validation', ?)", [sid, m["meter_id"], value, d.isoformat(), _now(db)])
    return {"submission_id": sid, "meter_id": m["meter_id"], "value": value, "read_date": d.isoformat(), "status": "pending_validation", "note": "The bill is not recalculated until the reading is validated."}
