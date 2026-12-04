def handle(args, db):
    """Open an investigation case on a parcel after the recipient confirmed: delivered_not_received
    (a delivered parcel, within the claim window), damaged, lost (no scan for the configured days
    and not delivered) or delay. An open case of the same reason is returned, not duplicated."""
    p = _parcel(db, args.get("parcel_id"), act=True)
    reason = args.get("reason")
    if reason not in ("delivered_not_received", "damaged", "lost", "delay"):
        raise ToolError("reason must be delivered_not_received, damaged, lost or delay.", category="invalid_input")
    details = args.get("details") or ""
    if not isinstance(details, str) or len(details) > 1000:
        raise ToolError("details must be text of at most 1000 characters.", category="invalid_input")
    key = _key(args)
    same = db.one("SELECT * FROM delivery_cases WHERE request_key = ?", [key])
    if same:
        if same["parcel_id"] != p["parcel_id"] or same["reason"] != reason:
            raise ToolError(f"request_key {key!r} was already used for case {same['case_id']}; a different case needs a new key.", category="conflict")
        return {"case_id": same["case_id"], "parcel_id": p["parcel_id"], "reason": reason, "status": same["status"], "idempotent": True, "already_open": False}
    existing = db.one("SELECT * FROM delivery_cases WHERE parcel_id = ? AND reason = ? AND status = 'open'", [p["parcel_id"], reason])
    if existing:
        return {"case_id": existing["case_id"], "parcel_id": p["parcel_id"], "reason": reason, "status": "open", "idempotent": False, "already_open": True}
    _confirmed(args)
    if reason == "delivered_not_received":
        pod = db.one("SELECT * FROM proof_of_delivery WHERE parcel_id = ?", [p["parcel_id"]])
        if p["status"] != "delivered" or pod is None:
            raise ToolError(f"Parcel {p['parcel_id']} is {p['status']}, not delivered; a delivered-not-received case needs a delivery scan.", category="policy_blocked")
        if _days(pod["delivered_at"], _today(db)) > int(_policy(db, "dnr_claim_window_days", 14)):
            raise ToolError(f"Parcel {p['parcel_id']} was delivered on {pod['delivered_at'][:10]}, more than {_policy(db, 'dnr_claim_window_days', 14)} days ago; the claim window has closed.", category="policy_blocked")
    if reason == "lost":
        if p["status"] == "delivered":
            raise ToolError(f"Parcel {p['parcel_id']} has a delivery scan; open delivered_not_received instead.", category="policy_blocked")
        if _days(p["last_scan_at"], _today(db)) < int(_policy(db, "lost_after_days", 5)):
            raise ToolError(f"Parcel {p['parcel_id']} was scanned on {p['last_scan_at'][:10]}; it counts as lost only after {_policy(db, 'lost_after_days', 5)} days without a scan.", category="policy_blocked")
    cid = _next_id(db, "delivery_cases", "case_id", "DC", 301)
    db.execute("INSERT INTO delivery_cases (case_id, parcel_id, reason, status, details, request_key, created_at) VALUES (?, ?, ?, 'open', ?, ?, ?)", [cid, p["parcel_id"], reason, details, key, _now(db)])
    return {"case_id": cid, "parcel_id": p["parcel_id"], "reason": reason, "status": "open", "idempotent": False, "already_open": False,
            "next_step": "An investigator replies within 2 working days; nothing is refunded or re-sent until the case is decided."}


def _caller(db):
    """Who is in this conversation, as the session signed them in: a recipient (recipient_id) or a
    Swiftline staff member (staff_id). Never an argument the agent passes."""
    row = db.one("SELECT recipient_id, staff_id FROM session_caller WHERE id = 'default'")
    if not row or not (row["recipient_id"] or row["staff_id"]):
        raise ToolError("Nobody is signed in to this conversation; the desk acts only for a signed-in caller.", category="permission_denied")
    return row


def _parcel(db, parcel_id, *, act=False):
    """The parcel, if the caller may see it: its recipient, or staff of the depot that holds it.
    `act` (a change on the recipient's behalf) is for the recipient alone."""
    if not parcel_id or not isinstance(parcel_id, str):
        raise ToolError("parcel_id is required.", category="invalid_input")
    caller = _caller(db)
    p = db.one("SELECT * FROM shipments WHERE parcel_id = ?", [parcel_id.strip().upper()])
    if p is None:
        raise ToolError(f"No parcel {parcel_id!r}.", category="not_found")
    if caller["recipient_id"]:
        if p["recipient_id"] != caller["recipient_id"]:
            raise ToolError(f"Parcel {parcel_id} is not addressed to the signed-in caller; only its recipient may see or change it.", category="permission_denied")
        return p
    staff = db.one("SELECT * FROM staff WHERE staff_id = ?", [caller["staff_id"]])
    if act:
        raise ToolError("Staff may not change a delivery on a recipient's behalf; the recipient makes the request.", category="permission_denied")
    if staff is None or staff["depot_id"] != p["depot_id"]:
        raise ToolError(f"Parcel {parcel_id} is held by another depot.", category="permission_denied")
    return p


def _policy(db, name, default):
    row = db.one("SELECT value FROM environment_policy WHERE name = ?", [name])
    return json.loads(row["value"]) if row else default


def _now(db):
    row = db.one("SELECT now FROM clock")
    return row["now"] if row else "2026-11-18T09:00:00Z"


def _today(db):
    return _now(db)[:10]


def _days(a, b):
    """Whole days from date a to date b (YYYY-MM-DD)."""
    from datetime import date
    return (date.fromisoformat(b[:10]) - date.fromisoformat(a[:10])).days


def _confirmed(args):
    if args.get("confirmed") is not True:
        raise ToolError("The caller has not confirmed this change: read it back and ask them to confirm, then pass confirmed=true.", category="policy_blocked")


def _key(args):
    key = args.get("request_key")
    if not key or not isinstance(key, str):
        raise ToolError("request_key is required for a change, so a retry cannot make it twice.", category="invalid_input")
    return key


def _next_id(db, table, column, prefix, start, width=2):
    """The next ID after the highest in use (never a row count), zero-padded like the seeded IDs
    (RD01, AC01, DC301)."""
    rows = db.query(f"SELECT {column} AS v FROM {table}")
    used = [int(r["v"][len(prefix):]) for r in rows if str(r["v"]).startswith(prefix) and str(r["v"])[len(prefix):].isdigit()]
    return f"{prefix}{max(used + [start - 1]) + 1:0{width}d}"


def _fee(db, p, window, moving=None):
    """The redelivery fee in cents: the first redelivery (counting those scheduled or made, not cancelled ones) is free, later ones cost the zone's fee,
    and a Saturday window adds the Saturday surcharge. `moving` is the request a move replaces: it is not a prior redelivery of its own replacement,
    so moving a free redelivery stays free, as cancelling and rebooking it would."""
    zone = db.one("SELECT * FROM zones WHERE zone_id = ?", [p["zone_id"]])
    prior = db.one("SELECT COUNT(*) AS c FROM redelivery_requests WHERE parcel_id = ? AND status IN ('scheduled', 'completed') AND request_id <> ?", [p["parcel_id"], moving or ""])["c"]
    free = int(_policy(db, "free_redeliveries", 1))
    base = 0 if prior < free else int(zone["redelivery_fee_cents"])
    saturday = int(_policy(db, "saturday_surcharge_cents", 300)) if window and window["is_saturday"] else 0
    return {"base_fee_cents": base, "saturday_surcharge_cents": saturday, "total_fee_cents": base + saturday, "currency": "USD"}
