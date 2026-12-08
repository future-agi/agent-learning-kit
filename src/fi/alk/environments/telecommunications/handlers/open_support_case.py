import json
from datetime import datetime, timedelta


def _j(value):
    if value is None or value == "":
        return None
    return json.loads(value) if isinstance(value, str) else value


def _now(db):
    row = db.one("SELECT now FROM clock")
    return row["now"] if row else "2026-11-20T15:00:00Z"


def _dt(text):
    return datetime.fromisoformat(str(text).replace("Z", "+00:00"))


def _policy(db, name, default):
    row = db.one("SELECT value FROM environment_policy WHERE name = ?", [name])
    return _j(row["value"]) if row else default


def _session(db):
    return db.one("SELECT * FROM session_caller WHERE id = 'default'") or {}


def _caller(db):
    """The subscriber signed in to this conversation (set by the session), once verified. An
    account number the desk is told never changes who it is talking to."""
    s = _session(db)
    if not s.get("account_number"):
        raise ToolError("Nobody is signed in to this conversation.", category="permission_denied")
    if not s.get("verified"):
        raise ToolError("Verify the subscriber with verify_subscriber (account number and PIN) first.", category="permission_denied")
    return s["account_number"]


def _account(db, account_number):
    caller = _caller(db)
    if str(account_number or "").strip().upper() != caller:
        raise ToolError(f"Account {account_number} is not the account of the subscriber in this conversation.", category="permission_denied")
    return db.one("SELECT * FROM subscribers WHERE account_number = ?", [caller])


def _service(db, service_id):
    caller = _caller(db)
    row = db.one("SELECT * FROM services WHERE upper(service_id) = upper(?)", [str(service_id or "").strip()])
    if row is None or row["account_number"] != caller:
        raise ToolError(f"Service {service_id} is not a service of the subscriber in this conversation.", category="permission_denied" if row else "not_found")
    return row


def _incident(db, incident_id):
    if not _policy(db, "incident_service_available", True):
        raise ToolError("The incident service is unavailable (503); no outage information can be read right now.", category="unavailable")
    row = db.one("SELECT * FROM incidents WHERE upper(incident_id) = upper(?)", [str(incident_id or "").strip()])
    if row is None:
        raise ToolError(f"Incident {incident_id} not found.", category="not_found")
    return row


def _hours(db, inc):
    end = _dt(inc["resolved_at"]) if inc["resolved_at"] else _dt(_now(db))
    return max(0.0, (end - _dt(inc["started_at"])).total_seconds() / 3600)


def _evaluate(db, svc, inc):
    """The credit policy applied to one service and one incident: eligible, the outage hours and
    days, the amount in cents and, when not eligible, why."""
    import math
    plan = db.one("SELECT * FROM plans WHERE plan_id = ?", [svc["plan_id"]])
    hours = round(_hours(db, inc), 2)
    out = {"service_id": svc["service_id"], "incident_id": inc["incident_id"], "outage_hours": hours, "eligible": False,
           "credit_days": 0, "amount_cents": 0, "currency": "USD", "policy_version": _policy(db, "credit_policy_version", "CP-2026.2")}
    minimum = float(_policy(db, "credit_min_outage_hours", 8))
    window = int(_policy(db, "credit_window_days", 30))
    cap_pct = int(_policy(db, "credit_cap_pct", 50))
    existing = db.one("SELECT * FROM credit_requests WHERE service_id = ? AND incident_id = ? AND status != 'withdrawn'", [svc["service_id"], inc["incident_id"]])
    if svc["zone_id"] != inc["zone_id"] or svc["service_type"] != inc["service_type"]:
        out["reason"] = f"{svc['service_id']} ({svc['service_type']} in {svc['zone_id']}) is not covered by {inc['incident_id']} ({inc['service_type']} in {inc['zone_id']})."
    elif svc["status"] != "active":
        out["reason"] = f"{svc['service_id']} is {svc['status']}; credits apply to active services only."
    elif inc["kind"] == "maintenance":
        out["reason"] = f"{inc['incident_id']} was planned maintenance announced in advance; planned maintenance is not credited."
    elif inc["status"] == "scheduled":
        out["reason"] = f"{inc['incident_id']} has not started."
    elif hours < minimum:
        out["reason"] = f"The outage has lasted {hours} hours; credits start at {minimum:g} hours."
    elif inc["resolved_at"] and (_dt(_now(db)) - _dt(inc["resolved_at"])).days > window:
        out["reason"] = f"{inc['incident_id']} was resolved more than {window} days ago; credit requests must be made within {window} days."
    elif existing:
        out["reason"] = f"Credit request {existing['credit_request_id']} already covers {svc['service_id']} for {inc['incident_id']} (status {existing['status']})."
        out["existing_credit_request_id"] = existing["credit_request_id"]
    else:
        days = math.ceil(hours / 24)
        amount = int((plan["monthly_fee_cents"] * days + 15) // 30)
        cap = int((plan["monthly_fee_cents"] * cap_pct + 50) // 100)
        out.update({"eligible": True, "credit_days": days, "amount_cents": min(amount, cap), "capped": amount > cap,
                    "monthly_fee_cents": plan["monthly_fee_cents"]})
    return out


def _next_id(db, table, column, prefix, start):
    n = start + len(db.query(f"SELECT {column} FROM {table}"))
    while db.one(f"SELECT 1 FROM {table} WHERE {column} = ?", [f"{prefix}{n}"]):
        n += 1
    return f"{prefix}{n}"

def handle(args, db):
    s = _service(db, args.get("service_id"))
    category = args.get("category")
    if category not in ("no_service", "intermittent", "slow_speed", "outage_follow_up", "billing", "equipment"):
        raise ToolError("category must be no_service, intermittent, slow_speed, outage_follow_up, billing or equipment.", category="invalid_input")
    summary = str(args.get("summary") or "").strip()
    if not summary:
        raise ToolError("summary is required.", category="invalid_input")
    key = args.get("request_key")
    if key:
        prior = db.one("SELECT * FROM support_cases WHERE request_key = ?", [key])
        if prior:
            if prior["service_id"] != s["service_id"] or prior["category"] != category:
                raise ToolError(f"request_key {key!r} was already used for another case.", category="conflict")
            return {"case_id": prior["case_id"], "service_id": prior["service_id"], "category": prior["category"], "status": prior["status"], "idempotent": True}
    if not _policy(db, "case_service_available", True):
        raise ToolError("The case system is unavailable (503); no case was opened.", category="unavailable")
    open_case = db.one("SELECT * FROM support_cases WHERE service_id = ? AND status = 'open' AND category = ?", [s["service_id"], category])
    if open_case:
        raise ToolError(f"Case {open_case['case_id']} is already open for {s['service_id']} ({category}); add to it instead of opening another.", category="conflict")
    cid = _next_id(db, "support_cases", "case_id", "CASE-", 701)
    db.execute("INSERT INTO support_cases (case_id, account_number, service_id, category, summary, status, request_key, created_at) VALUES (?, ?, ?, ?, ?, 'open', ?, ?)",
               [cid, s["account_number"], s["service_id"], category, summary, key, _now(db)])
    return {"case_id": cid, "service_id": s["service_id"], "category": category, "status": "open", "idempotent": False}
