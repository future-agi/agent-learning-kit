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

def handle(args, db):
    return {
        "reporting_date": _now(db)[:10],
        "outstanding_rule": _policy(db, "outstanding_rule", ""),
        "outstanding_statuses": [x.strip() for x in str(_policy(db, "outstanding_statuses", "open")).split(",") if x.strip()],
        "aging_buckets_days": [int(x) for x in str(_policy(db, "aging_buckets_days", "0,30,60")).split(",") if x.strip()],
        "currencies_minor_units": {k.strip(): int(v) for k, v in (x.split(":") for x in str(_policy(db, "currencies_minor_units", "usd:2,eur:2,inr:2")).split(",") if ":" in x)},
        "classifications": ["paid", "partially_paid", "unpaid", "pending_payment", "failed_payment", "credited", "void"],
        "anomaly_types": ["partial_payment", "overdue", "pending_payment", "failed_payment", "duplicate_event", "inconsistent_customer_mapping", "credited_after_payment", "stale_event_snapshot"],
        "read_only": True,
    }
