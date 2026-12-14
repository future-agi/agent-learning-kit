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

def handle(args, db):
    query = args.get("query")
    if not isinstance(query, str) or not query.strip():
        raise ToolError("query is required", category="invalid_input")
    words = [w for w in query.lower().replace("_", " ").split() if len(w) > 2]
    found = []
    for m in db.query("SELECT * FROM stripe_api_methods ORDER BY operation_id"):
        hay = f"{m['operation_id']} {m['path']} {m['summary']}".lower().replace("_", " ")
        score = sum(1 for w in words if w in hay)
        if score:
            found.append((-score, m["operation_id"], m))
    found.sort(key=lambda x: (x[0], x[1]))
    return {"methods": [{"operation_id": m["operation_id"], "method": m["method"], "path": m["path"], "summary": m["summary"]} for _, _, m in found[:10]]}
