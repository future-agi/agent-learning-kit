def handle(args, db):
    """Book a home redelivery of a failed or held parcel into an offered window, after the recipient
    confirmed the window and any fee. One active redelivery per parcel; a request_key replays only
    the same booking; the attempt limit, the zone's service and the window's capacity are enforced."""
    p = _parcel(db, args.get("parcel_id"), act=True)
    window_id = str(args.get("window_id") or "")
    if not window_id:
        raise ToolError("window_id is required.", category="invalid_input")
    key = _key(args)
    instructions = args.get("access_instructions") or ""
    if not isinstance(instructions, str) or len(instructions) > 300:
        raise ToolError("access_instructions must be text of at most 300 characters.", category="invalid_input")
    code = args.get("access_code") or ""
    if not isinstance(code, str) or len(code) > 20:
        raise ToolError("access_code must be the gate or door code as text (at most 20 characters).", category="invalid_input")
    same = db.one("SELECT * FROM redelivery_requests WHERE request_key = ?", [key])
    if same:
        if same["parcel_id"] != p["parcel_id"] or same["window_id"] != window_id:
            raise ToolError(f"request_key {key!r} was already used for redelivery {same['request_id']}; a different booking needs a new key.", category="conflict")
        return _answer(db, same, "Existing redelivery returned (idempotent replay).", idempotent=True)
    _confirmed(args)
    if not _policy(db, "dispatch_service_available", True):
        raise ToolError("The dispatch scheduling service is not responding; nothing was booked. Try again later or hand off.", category="unavailable")
    active = db.one("SELECT * FROM redelivery_requests WHERE parcel_id = ? AND status = 'scheduled'", [p["parcel_id"]])
    if active:
        if active["window_id"] == window_id:
            return _answer(db, active, f"Redelivery {active['request_id']} already books this window; nothing new was booked.", already=True)
        raise ToolError(f"Redelivery {active['request_id']} already books window {active['window_id']} for {p['parcel_id']}; move it with reschedule_redelivery (or cancel it) rather than booking a second window.", category="conflict")
    if p["status"] not in ("delivery_failed", "held_at_depot"):
        raise ToolError(f"Parcel {p['parcel_id']} is {p['status']}; a redelivery is booked only after a failed attempt.", category="policy_blocked")
    limit = int(_policy(db, "max_delivery_attempts", 3))
    if p["attempts_made"] >= limit:
        raise ToolError(f"All {limit} delivery attempts for {p['parcel_id']} have been made; no further redelivery is allowed. The parcel can be collected from a pickup point.", category="policy_blocked")
    zone = db.one("SELECT * FROM zones WHERE zone_id = ?", [p["zone_id"]])
    if not zone["home_redelivery"]:
        raise ToolError(f"{zone['name']} has no home redelivery; arrange a pickup instead.", category="policy_blocked")
    w = db.one("SELECT * FROM delivery_windows WHERE window_id = ?", [window_id])
    if w is None or w["zone_id"] != p["zone_id"]:
        raise ToolError(f"Window {window_id!r} is not offered for {p['parcel_id']}'s delivery zone.", category="not_found")
    ahead = _days(_today(db), w["date"])
    if not 1 <= ahead <= int(_policy(db, "booking_horizon_days", 5)):
        raise ToolError(f"Window {window_id} on {w['date']} is outside the booking horizon (tomorrow to {_policy(db, 'booking_horizon_days', 5)} days ahead).", category="policy_blocked")
    if w["booked"] >= w["capacity"]:
        raise ToolError(f"Window {window_id} is full.", category="conflict")
    fee = _fee(db, p, w)
    rid = _next_id(db, "redelivery_requests", "request_id", "RD", 5)
    now = _now(db)
    db.execute(
        "INSERT INTO redelivery_requests (request_id, parcel_id, window_id, status, fee_cents, access_instructions, access_code, request_key, prior_status, created_at) VALUES (?, ?, ?, 'scheduled', ?, ?, ?, ?, ?, ?)",
        [rid, p["parcel_id"], window_id, fee["total_fee_cents"], instructions, code.strip(), key, p["status"], now],
    )
    db.execute("UPDATE delivery_windows SET booked = booked + 1 WHERE window_id = ?", [window_id])
    db.execute("UPDATE shipments SET status = 'redelivery_scheduled', version = version + 1 WHERE parcel_id = ?", [p["parcel_id"]])
    row = db.one("SELECT * FROM redelivery_requests WHERE request_id = ?", [rid])
    return _answer(db, row, f"Redelivery {rid} booked for {w['date']} {w['start_time']}-{w['end_time']}.")


def _answer(db, r, message, idempotent=False, already=False):
    w = db.one("SELECT * FROM delivery_windows WHERE window_id = ?", [r["window_id"]])
    return {"request_id": r["request_id"], "parcel_id": r["parcel_id"], "window_id": r["window_id"], "date": w["date"], "start": w["start_time"], "end": w["end_time"],
            "status": r["status"], "fee_cents": r["fee_cents"], "access_instructions": r["access_instructions"], "access_code": r["access_code"], "idempotent": idempotent, "already_scheduled": already, "message": message}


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
