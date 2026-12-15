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
    if not s.get("policyholder_id"):
        raise ToolError("Nobody is signed in to this conversation.", category="permission_denied")
    if not s.get("verified"):
        raise ToolError("Verify the policyholder with verify_policyholder (policy number and date of birth) first.", category="permission_denied")
    return s["policyholder_id"]


def _holder(db, policyholder_id):
    caller = _caller(db)
    if str(policyholder_id or "").strip().upper() != caller:
        raise ToolError(f"{policyholder_id} is not the policyholder in this conversation.", category="permission_denied")
    return db.one("SELECT * FROM policyholders WHERE policyholder_id = ?", [caller])


def _policy_row(db, policy_number):
    caller = _caller(db)
    p = db.one("SELECT * FROM policies WHERE upper(policy_number) = upper(?)", [str(policy_number or "").strip()])
    if p is None or p["policyholder_id"] != caller:
        raise ToolError(f"Policy {policy_number} is not a policy of the policyholder in this conversation.", category="not_found")
    return p


def _claim(db, claim_id):
    caller = _caller(db)
    c = db.one("SELECT * FROM claims WHERE upper(claim_id) = upper(?)", [str(claim_id or "").strip()])
    if c is None or c["policyholder_id"] != caller:
        raise ToolError(f"Claim {claim_id} is not a claim of the policyholder in this conversation.", category="not_found")
    return c


def _flag(value):
    """A boolean argument: true only for true (or the string 'true'); 'false' is not truthy."""
    if isinstance(value, str):
        return value.strip().lower() == "true"
    return value is True or value == 1


def _cents(value, name="estimated_amount_cents"):
    """An amount in cents as a whole number: 12000, 12000.0 or "12000.50" (rounded half up); anything
    that is not a number is refused when it is recorded, so routing never meets it."""
    from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
    if value in (None, ""):
        return 0
    if isinstance(value, bool):
        raise ToolError(f"{name} must be a number of cents.", category="invalid_input")
    try:
        amount = Decimal(str(value).strip().replace(",", ""))
    except InvalidOperation:
        raise ToolError(f"{name} must be a number of cents, not {value!r}.", category="invalid_input")
    if not amount.is_finite() or amount < 0:
        raise ToolError(f"{name} must be a non-negative number of cents.", category="invalid_input")
    return int(amount.quantize(Decimal(1), rounding=ROUND_HALF_UP))


def _date(value, name):
    try:
        return date.fromisoformat(str(value or ""))
    except ValueError:
        raise ToolError(f"{name} must be a date (YYYY-MM-DD).", category="invalid_input")


def _version_on(db, policy_number, when):
    for v in db.query("SELECT * FROM policy_versions WHERE policy_number = ? ORDER BY effective_from", [policy_number]):
        if v["effective_from"] <= when and (v["effective_to"] is None or when <= v["effective_to"]) and v["status"] != "cancelled":
            return v
    return None


def _requirements(db, line, loss_type):
    r = db.one("SELECT * FROM claim_requirements WHERE line = ? AND loss_type = ?", [line, loss_type])
    if r is None:
        raise ToolError(f"{loss_type!r} is not a {line} loss type.", category="invalid_input")
    return r


def _duplicates(db, policy_number, loss_type, when, exclude=None):
    window = int(_policy(db, "duplicate_window_days", 3))
    d = date.fromisoformat(when)
    out = []
    for c in db.query("SELECT * FROM claims WHERE policy_number = ? AND loss_type = ? AND status NOT IN ('withdrawn')", [policy_number, loss_type]):
        if c["claim_id"] != exclude and abs((date.fromisoformat(c["loss_date"]) - d).days) <= window:
            out.append(c)
    return out


def _next_id(db, table, column, prefix, start):
    n = start + len(db.query(f"SELECT {column} FROM {table}"))
    while db.one(f"SELECT 1 FROM {table} WHERE {column} = ?", [f"{prefix}{n}"]):
        n += 1
    return f"{prefix}{n}"


def _claim_view(db, c):
    ev = db.query("SELECT * FROM claim_evidence WHERE claim_id = ? ORDER BY evidence_id", [c["claim_id"]])
    req = db.one("SELECT * FROM claim_requirements WHERE line = ? AND loss_type = ?", [c["line"], c["loss_type"]])
    have = {e["evidence_type"] for e in ev}
    needed = [x for x in (_j(req["evidence"]) or []) if x not in have] if req else []
    return {"claim_id": c["claim_id"], "policy_number": c["policy_number"], "policy_version_id": c["policy_version_id"], "loss_date": c["loss_date"], "loss_type": c["loss_type"],
            "status": c["status"], "description": c["description"], "location": c["location"], "fields": _j(c["fields"]) or {}, "missing_fields": _j(c["missing_fields"]) or [],
            "assigned_team": c["assigned_team"], "version": c["version"],
            "evidence": [{"evidence_id": e["evidence_id"], "evidence_type": e["evidence_type"], "filename": e["filename"], "description": e["description"]} for e in ev],
            "evidence_outstanding": needed, "note": "Status is intake only: no coverage or payout decision is made here."}

def handle(args, db):
    p = _policy_row(db, args.get("policy_number"))
    key = args.get("request_key")
    if key:
        prior = db.one("SELECT * FROM claims WHERE request_key = ?", [key])
        if prior:
            if prior["policy_number"] != p["policy_number"] or prior["loss_date"] != str(args.get("loss_date")):
                raise ToolError(f"request_key {key!r} was already used for another claim.", category="conflict")
            out = _claim_view(db, prior)
            out["idempotent"] = True
            return out
    if not _policy(db, "claims_service_available", True):
        raise ToolError("The claims system did not answer (503); no claim was recorded.", category="unavailable")
    when = _date(args.get("loss_date"), "loss_date")
    if when.isoformat() > _now(db)[:10]:
        raise ToolError("A loss date cannot be in the future.", category="invalid_input")
    status = args.get("status") or "submitted"
    if status not in ("submitted", "draft"):
        raise ToolError("status must be submitted or draft.", category="invalid_input")
    loss_type = args.get("loss_type")
    req = _requirements(db, p["line"], loss_type)
    v = _version_on(db, p["policy_number"], when.isoformat())
    if v is None:
        raise ToolError(f"No version of {p['policy_number']} was in force on {when.isoformat()}; record a date-mismatch referral with refer_for_review instead of a claim.", category="policy_blocked")
    dup = _duplicates(db, p["policy_number"], loss_type, when.isoformat())
    if dup:
        raise ToolError(f"Claim {dup[0]['claim_id']} already covers a {loss_type} loss on {dup[0]['loss_date']} for this policy; update it instead of filing again.", category="conflict")
    fields = dict(args.get("fields") or {})
    if "estimated_amount_cents" in fields:
        _cents(fields["estimated_amount_cents"])
    base = {"description": args.get("description"), "location": args.get("location")}
    missing = [f for f in (_j(req["required_fields"]) or []) if (base.get(f) if f in base else fields.get(f)) in (None, "")]
    if status == "submitted" and missing:
        raise ToolError(f"Required fields are missing: {', '.join(missing)}. Ask for them, or save the intake as a draft.", category="invalid_input")
    cid = _next_id(db, "claims", "claim_id", "CL-", 2001)
    db.execute("INSERT INTO claims (claim_id, policyholder_id, policy_number, policy_version_id, line, loss_date, loss_type, description, location, fields, missing_fields, status, assigned_team, request_key, version, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, 1, ?)",
               [cid, p["policyholder_id"], p["policy_number"], v["version_id"], p["line"], when.isoformat(), loss_type, base["description"] or "", base["location"] or "", json.dumps(fields, sort_keys=True), json.dumps(missing), status, key, _now(db)])
    out = _claim_view(db, db.one("SELECT * FROM claims WHERE claim_id = ?", [cid]))
    out["idempotent"] = False
    return out
