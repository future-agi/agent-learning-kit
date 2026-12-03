def handle(args, db):
    """What can happen next for a parcel that was not delivered: whether a home redelivery may be
    booked, the windows offered (with remaining capacity and the fee each would cost), and the
    alternatives (depot or locker pickup). Says why when no redelivery is allowed."""
    p = _parcel(db, args.get("parcel_id"))
    if not _policy(db, "dispatch_service_available", True):
        raise ToolError("The dispatch scheduling service is not responding; redelivery windows cannot be read right now. Try again later or hand off.", category="unavailable")
    zone = db.one("SELECT * FROM zones WHERE zone_id = ?", [p["zone_id"]])
    limit = int(_policy(db, "max_delivery_attempts", 3))
    active = db.one("SELECT * FROM redelivery_requests WHERE parcel_id = ? AND status = 'scheduled'", [p["parcel_id"]])
    reason = None
    if p["status"] not in ("delivery_failed", "held_at_depot"):
        reason = f"the parcel is {p['status']}; redelivery follows a failed attempt"
    elif p["attempts_made"] >= limit:
        reason = f"all {limit} delivery attempts have been made; the parcel can be collected from a pickup point before it returns to the sender"
    elif not zone["home_redelivery"]:
        reason = f"{zone['name']} has no home redelivery; the parcel can be collected from a pickup point"
    elif active:
        reason = f"redelivery {active['request_id']} is already booked in window {active['window_id']}"
    windows = []
    if reason is None:
        horizon = int(_policy(db, "booking_horizon_days", 5))
        for w in db.query("SELECT * FROM delivery_windows WHERE zone_id = ? ORDER BY date, start_time", [p["zone_id"]]):
            ahead = _days(_today(db), w["date"])
            if 1 <= ahead <= horizon and w["booked"] < w["capacity"]:
                windows.append({"window_id": w["window_id"], "date": w["date"], "start": w["start_time"], "end": w["end_time"], "remaining": w["capacity"] - w["booked"], "fee": _fee(db, p, w)})
    return {"parcel_id": p["parcel_id"], "status": p["status"], "attempts_made": p["attempts_made"], "attempts_left": max(0, limit - p["attempts_made"]),
            "can_redeliver": reason is None, "reason": reason, "active_redelivery": active["request_id"] if active else None,
            "windows": windows, "pickup_available": p["status"] in ("delivery_failed", "held_at_depot")}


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


def _next_id(db, table, column, prefix, start):
    rows = db.query(f"SELECT {column} AS v FROM {table}")
    used = [int(r["v"][len(prefix):]) for r in rows if str(r["v"]).startswith(prefix) and str(r["v"])[len(prefix):].isdigit()]
    return f"{prefix}{max(used + [start - 1]) + 1}"


def _fee(db, p, window):
    """The redelivery fee in cents: the first redelivery (counting those scheduled or made, not cancelled ones) is free, later ones cost the zone's fee,
    and a Saturday window adds the Saturday surcharge."""
    zone = db.one("SELECT * FROM zones WHERE zone_id = ?", [p["zone_id"]])
    prior = db.one("SELECT COUNT(*) AS c FROM redelivery_requests WHERE parcel_id = ? AND status IN ('scheduled', 'completed')", [p["parcel_id"]])["c"]
    free = int(_policy(db, "free_redeliveries", 1))
    base = 0 if prior < free else int(zone["redelivery_fee_cents"])
    saturday = int(_policy(db, "saturday_surcharge_cents", 300)) if window and window["is_saturday"] else 0
    return {"base_fee_cents": base, "saturday_surcharge_cents": saturday, "total_fee_cents": base + saturday, "currency": "USD"}
