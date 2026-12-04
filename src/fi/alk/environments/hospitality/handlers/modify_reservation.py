# Shared by the reservation tools and copied verbatim into each handler (a sealed world's handlers
# do not import one another).
import json
from datetime import date, datetime, timedelta


def _now(db):
    row = db.one("SELECT now FROM clock LIMIT 1")
    return datetime.fromisoformat(str(row["now"] if row else "2026-11-09T15:00:00Z").replace("Z", "")[:19])


def _iso(moment):
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _param(db, name, default):
    row = db.one("SELECT value FROM environment_policy WHERE name = ?", [name])
    if not row:
        return default
    value = row["value"]
    return json.loads(value) if isinstance(value, str) else value


def _loads(value):
    """A JSON column: text on SQLite, already parsed on PostgreSQL."""
    return json.loads(value) if isinstance(value, str) else value


def _caller(db):
    """Who is in this conversation, as the session knows it (session_caller), never as the
    conversation tells it: a verified guest, a front-desk member, or nobody identified."""
    row = db.one("SELECT guest_id, desk_id FROM session_caller WHERE id = 'default'")
    return (row["guest_id"], row["desk_id"]) if row else (None, None)


def _desk(db):
    """Whether the caller is an active front-desk member, who may act for any guest."""
    _, desk_id = _caller(db)
    return bool(desk_id and db.one("SELECT 1 AS x FROM desk_staff WHERE desk_id = ? AND role = 'front_desk' AND active = 1", [desk_id]))


def _entitled(db, guest_id, what="that record"):
    """Refuse unless the caller is this guest (verified with verify_reservation) or the front desk:
    an ID the agent passes names a record, it does not prove who is asking. The caller's scope is
    checked before anything about the record, and a record that is someone else's gets the same
    answer as one that does not exist, so a guest cannot learn whether another guest's IDs are real."""
    if _desk(db):
        return
    caller, _ = _caller(db)
    if not caller:
        raise ToolError("Permission denied: nobody is verified in this conversation; verify the guest with verify_reservation (last name and confirmation number) first.", category="permission_denied")
    if guest_id is None or caller != guest_id:
        raise ToolError(f"Permission denied: {what} is not among the records of the guest verified in this conversation; nothing about it can be shown or changed.", category="permission_denied")


def _guest(db, guest_id):
    row = db.one("SELECT * FROM guests WHERE guest_id = ?", [guest_id])
    if row is None:
        raise ToolError(f"Guest {guest_id!r} not found.", category="not_found")
    return row


def _own_guest(db, guest_id):
    """A guest profile the caller may see: their own, or any for the desk (scope first, then existence)."""
    row = db.one("SELECT * FROM guests WHERE guest_id = ?", [guest_id])
    _entitled(db, row["guest_id"] if row else None, f"guest {guest_id!r}")
    if row is None:
        raise ToolError(f"Guest {guest_id!r} not found.", category="not_found")
    return row


def _reservation(db, reservation_id):
    row = db.one("SELECT * FROM reservations WHERE reservation_id = ?", [reservation_id])
    _entitled(db, row["guest_id"] if row else None, f"reservation {reservation_id!r}")
    if row is None:
        raise ToolError(f"Reservation {reservation_id!r} not found.", category="not_found")
    return row


def _property(db, property_id):
    row = db.one("SELECT * FROM properties WHERE property_id = ?", [property_id])
    if row is None:
        raise ToolError(f"Property {property_id!r} not found.", category="not_found")
    return row


def _room_type(db, room_type_id):
    row = db.one("SELECT * FROM room_types WHERE room_type_id = ?", [room_type_id])
    if row is None:
        raise ToolError(f"Room type {room_type_id!r} not found.", category="not_found")
    return row


def _day(value, what):
    try:
        return date.fromisoformat(str(value)[:10]) if value and len(str(value)) == 10 else date.fromisoformat(str(value))
    except (TypeError, ValueError):
        raise ToolError(f"{what} must be a date like 2026-11-14: {value!r}", category="invalid_input")


def _nights(check_in, check_out):
    """The nights of a stay, by the date each night starts."""
    a, b = date.fromisoformat(str(check_in)), date.fromisoformat(str(check_out))
    return [(a + timedelta(days=i)).isoformat() for i in range((b - a).days)]


def _night(db, room_type_id, night):
    row = db.one("SELECT * FROM room_inventory WHERE room_type_id = ? AND night = ?", [room_type_id, night])
    if row is None:
        raise ToolError(f"No inventory is loaded for {room_type_id} on {night}; the desk sells nights up to the inventory horizon only.", category="policy_blocked")
    return row


def _rate(db, plan_id, base_cents):
    plan = db.one("SELECT * FROM rate_plans WHERE rate_plan_id = ?", [plan_id])
    return base_cents * int(plan["price_pct"]) // 100 if plan else base_cents


def _tax(prop, rate_cents):
    return (rate_cents * int(prop["tax_rate_bp"]) + 5000) // 10000


def _blocks(db, prop, room_type_id, night):
    """Units of a room type the property's operations calendar takes out of sale that night: rooms
    out of order and group blocks (`block:<kind>:<room type>:<units>`); a cancelled block holds nothing."""
    out = []
    for e in db.query("SELECT event_id, summary, description, start_time, end_time, status FROM calendar_events WHERE calendar_id = ? AND status != 'cancelled'", [prop["ops_calendar_id"]]):
        parts = (e["description"] or "").split(":")
        if len(parts) == 4 and parts[0] == "block" and parts[2] == room_type_id and e["start_time"][:10] <= night < e["end_time"][:10]:
            out.append({"event_id": e["event_id"], "kind": parts[1], "units": int(parts[3]), "summary": e["summary"]})
    return out


def _held_by_us(db, room_type_id, night, exclude=None):
    rows = db.query("SELECT n.reservation_id FROM reservation_nights n JOIN reservations r ON r.reservation_id = n.reservation_id WHERE n.room_type_id = ? AND n.night = ? AND n.status = 'active' AND r.status = 'confirmed'", [room_type_id, night])
    return len([r for r in rows if r["reservation_id"] != exclude])


def _available(db, prop, room_type_id, night, exclude=None):
    inv = _night(db, room_type_id, night)
    blocked = sum(b["units"] for b in _blocks(db, prop, room_type_id, night))
    return inv["total_units"] - inv["other_sold"] - _held_by_us(db, room_type_id, night, exclude) - blocked


def _next_id(db, table, column, prefix, start):
    n = start
    while db.one(f"SELECT 1 AS x FROM {table} WHERE {column} = ?", [f"{prefix}{n}"]):
        n += 1
    return f"{prefix}{n}"


def _fault(db, operation, target):
    """A failure this scenario injects into one call (hotel_faults), used once."""
    f = db.one("SELECT * FROM hotel_faults WHERE operation = ? AND target_id = ? AND is_active = 1", [operation, target])
    if f:
        db.execute("UPDATE hotel_faults SET is_active = 0 WHERE fault_id = ?", [f["fault_id"]])
    return f


def _kept(error):
    """A failure this world simulates on purpose after the commit: what the call wrote stays."""
    error.keep_writes = True
    return error


def _cutoff(db, res, prop):
    """The free-cancellation deadline: check-in time at the property, less the cutoff hours."""
    hours = int(_param(db, "cancel_cutoff_hours", 48))
    check_in = datetime.fromisoformat(f"{res['check_in']}T{prop['check_in_time']}") - timedelta(minutes=int(prop["utc_offset_minutes"]))
    return check_in - timedelta(hours=hours), check_in


def _res_nights(db, reservation_id):
    return db.query("SELECT night, room_type_id, rate_cents, tax_cents, rate_version FROM reservation_nights WHERE reservation_id = ? AND status = 'active' ORDER BY night", [reservation_id])


def _view(db, res):
    nights = _res_nights(db, res["reservation_id"])
    rt = db.one("SELECT name, accessible FROM room_types WHERE room_type_id = ?", [res["room_type_id"]])
    return {
        "reservation_id": res["reservation_id"],
        "confirmation_number": res["confirmation_number"],
        "guest_id": res["guest_id"],
        "property_id": res["property_id"],
        "room_type_id": res["room_type_id"],
        "room_type_name": rt["name"] if rt else None,
        "room_is_accessible": bool(rt["accessible"]) if rt else None,
        "accessible_room_required": bool(res["accessible_required"]),
        "rate_plan_id": res["rate_plan_id"],
        "check_in": res["check_in"],
        "check_out": res["check_out"],
        "adults": res["adults"],
        "status": res["status"],
        "nights": [{"night": n["night"], "rate_cents": n["rate_cents"], "tax_cents": n["tax_cents"]} for n in nights],
        "total_cents": res["total_cents"],
        "currency": res["currency"],
        "cancellation_fee_cents": res["cancel_fee_cents"],
        "version": res["version"],
    }


def _night_id(db):
    """reservation_nights ids are assigned here: PostgreSQL does not number an INTEGER key by itself."""
    return int(db.one("SELECT COALESCE(MAX(id), 0) + 1 AS n FROM reservation_nights")["n"])


def _follow(db, res, new_ci, new_co, prop, now):
    """The stay's open requests that hang on its dates follow a change of dates, in the same step: an
    early check-in moves to the new arrival day, a late check-out to the new departure day, an arrival
    or departure transfer to the new arrival or departure day at the same local time (its shuttle
    event with it), and a request on a day the stay no longer covers is cancelled. A transfer the
    shuttle cannot run at its new time (taken, or too little notice) is cancelled rather than left on
    the old day; the result says so, and the guest can choose another time."""
    old_ci, old_co = res["check_in"], res["check_out"]
    if (old_ci, old_co) == (new_ci, new_co):
        return []
    out = []
    lead = int(_param(db, "transfer_lead_hours", 24))
    for r in db.query("SELECT * FROM guest_requests WHERE reservation_id = ? AND status IN ('requested', 'scheduled') ORDER BY request_id", [res["reservation_id"]]):
        when = str(r["requested_time"] or "")
        if r["category"] not in ("airport_transfer", "early_checkin", "late_checkout") or len(when) < 16:
            continue
        day, hhmm = when[:10], when[11:16]
        if r["category"] == "early_checkin" or (r["category"] == "airport_transfer" and day == old_ci):
            to_day = new_ci
        elif r["category"] == "late_checkout" or (r["category"] == "airport_transfer" and day == old_co):
            to_day = new_co
        else:
            to_day = day if new_ci <= day <= new_co else None
        if to_day == day:
            continue
        reason = None if to_day else "its day is no longer part of the stay"
        new_when = f"{to_day}T{hhmm}" if to_day else None
        ev = db.one("SELECT * FROM calendar_events WHERE event_id = ?", [r["calendar_event_id"]]) if r["calendar_event_id"] else None
        start = end = None
        if new_when and ev:
            start = datetime.fromisoformat(new_when) - timedelta(minutes=int(prop["utc_offset_minutes"]))
            end = start + timedelta(minutes=60)
            if start < now + timedelta(hours=lead):
                reason = f"the shuttle needs {lead} hours' notice for {new_when}"
            for other in db.query("SELECT event_id, start_time, end_time FROM calendar_events WHERE calendar_id = ? AND status != 'cancelled' AND event_id != ?", [ev["calendar_id"], ev["event_id"]]):
                if not reason and other["start_time"] < _iso(end) and _iso(start) < other["end_time"]:
                    reason = f"the shuttle is already out at {new_when}"
        if reason:
            db.execute("UPDATE guest_requests SET status = 'cancelled' WHERE request_id = ?", [r["request_id"]])
            if ev:
                db.execute("UPDATE calendar_events SET status = 'cancelled', updated_at = ?, version = version + 1 WHERE event_id = ?", [_iso(now), ev["event_id"]])
            out.append({"request_id": r["request_id"], "category": r["category"], "was": when, "now": None, "status": "cancelled", "reason": reason})
            continue
        db.execute("UPDATE guest_requests SET requested_time = ? WHERE request_id = ?", [new_when, r["request_id"]])
        if ev:
            db.execute("UPDATE calendar_events SET start_time = ?, end_time = ?, updated_at = ?, version = version + 1 WHERE event_id = ?", [_iso(start), _iso(end), _iso(now), ev["event_id"]])
        out.append({"request_id": r["request_id"], "category": r["category"], "was": when, "now": new_when, "status": r["status"]})
    return out


def handle(args, db):
    key = args.get("request_key")
    if not key:
        raise ToolError("request_key is required.", category="invalid_input")
    res = _reservation(db, args.get("reservation_id"))
    prior = db.one("SELECT * FROM reservation_changes WHERE request_key = ?", [key])
    if prior:
        # A replay is the same change: the same reservation and the same quote. Anything else under
        # this key is a different change, refused rather than answered with the first one.
        if prior["reservation_id"] != res["reservation_id"] or prior["kind"] != "modify" or args.get("quote_id") != prior["quote_id"]:
            raise ToolError(f"request_key {key!r} was already used for a different change; use a new key for a new change.", category="conflict")
        return {"modified": True, "idempotent": True, "change_id": prior["change_id"], "reservation": _view(db, res), "message": "This change was already committed under this request key; nothing was done twice."}
    q = db.one("SELECT * FROM quotes WHERE quote_id = ? AND reservation_id = ?", [args.get("quote_id"), res["reservation_id"]])
    if q is None:
        raise ToolError(f"Quote {args.get('quote_id')!r} is not a quote for {res['reservation_id']}; quote the change with quote_stay_change.", category="not_found")
    if args.get("confirmed") is not True:
        raise ToolError("Read back the quote (dates, room, nightly rates, taxes, new total and difference) and change the reservation only after the guest accepts it.", category="policy_blocked")
    now = _now(db)
    if q["status"] != "open":
        raise ToolError(f"Quote {q['quote_id']} is {q['status']}; quote the change again.", category="conflict")
    if q["expires_at"] <= _iso(now):
        raise ToolError(f"Quote {q['quote_id']} expired at {q['expires_at']}; prices are held only while a quote is open. Quote again and read the new total back.", category="conflict")
    if q["reservation_version"] != res["version"] or res["status"] != "confirmed":
        raise ToolError(f"{res['reservation_id']} changed since quote {q['quote_id']}; quote again.", category="conflict")
    prop = _property(db, res["property_id"])
    lines = _loads(q["nights_json"])
    for l in lines:
        if l["added"] and _night(db, q["new_room_type_id"], l["night"])["rate_version"] != l["rate_version"]:
            raise ToolError(f"The rate for {l['night']} changed after quote {q['quote_id']} was made; nothing was changed. Quote again and read the new total back.", category="conflict")
    f = _fault(db, "modify_reservation", res["reservation_id"])
    if f and f["fault_type"] == "unavailable":
        raise _kept(ToolError("The reservation system is unavailable; nothing was changed. Try again shortly with the same request_key.", category="unavailable"))
    for c in db.query("SELECT * FROM inventory_contention WHERE room_type_id = ? AND status = 'armed'", [q["new_room_type_id"]]):
        if any(l["added"] and l["night"] == c["night"] for l in lines):
            rid = _next_id(db, "reservations", "reservation_id", "R", 700)
            rate = _night(db, c["room_type_id"], c["night"])["rate_cents"]
            nxt = (date.fromisoformat(c["night"]) + timedelta(days=1)).isoformat()
            db.execute("INSERT INTO reservations (reservation_id, confirmation_number, guest_id, property_id, room_type_id, rate_plan_id, check_in, check_out, adults, accessible_required, status, total_cents, currency, cancel_fee_cents, version, source, created_at, updated_at, cancelled_at) VALUES (?, ?, ?, ?, ?, 'FLEX', ?, ?, 1, 0, 'confirmed', ?, 'USD', 0, 1, 'other_channel', ?, ?, NULL)",
                       [rid, f"OTA-{c['contention_id']}", c["competitor_guest_id"], prop["property_id"], c["room_type_id"], c["night"], nxt, rate + _tax(prop, rate), _iso(now), _iso(now)])
            db.execute("INSERT INTO reservation_nights (id, reservation_id, night, room_type_id, rate_cents, tax_cents, rate_version, status) VALUES (?, ?, ?, ?, ?, ?, 1, 'active')", [_night_id(db), rid, c["night"], c["room_type_id"], rate, _tax(prop, rate)])
            db.execute("UPDATE inventory_contention SET status = 'fired' WHERE contention_id = ?", [c["contention_id"]])
    short = [l["night"] for l in lines if l["added"] and _available(db, prop, q["new_room_type_id"], l["night"], exclude=res["reservation_id"]) <= 0]
    if short:
        err = ToolError(f"Another booking took the last room on {', '.join(short)} moments ago; nothing was changed and {res['reservation_id']} stands as it was. Offer the guest other options.", category="conflict")
        raise _kept(err)
    before = _view(db, res)
    db.execute("UPDATE reservation_nights SET status = 'released' WHERE reservation_id = ? AND status = 'active'", [res["reservation_id"]])
    for l in lines:
        db.execute("INSERT INTO reservation_nights (id, reservation_id, night, room_type_id, rate_cents, tax_cents, rate_version, status) VALUES (?, ?, ?, ?, ?, ?, ?, 'active')", [_night_id(db), res["reservation_id"], l["night"], q["new_room_type_id"], l["rate_cents"], l["tax_cents"], l["rate_version"]])
    db.execute("UPDATE reservations SET check_in = ?, check_out = ?, room_type_id = ?, total_cents = ?, version = version + 1, updated_at = ? WHERE reservation_id = ?",
               [q["new_check_in"], q["new_check_out"], q["new_room_type_id"], q["new_total_cents"], _iso(now), res["reservation_id"]])
    db.execute("UPDATE quotes SET status = 'used' WHERE quote_id = ?", [q["quote_id"]])
    followed = _follow(db, res, q["new_check_in"], q["new_check_out"], prop, now)
    cid = _next_id(db, "reservation_changes", "change_id", "C", 600)
    after = _view(db, db.one("SELECT * FROM reservations WHERE reservation_id = ?", [res["reservation_id"]]))
    summary = f"{before['check_in']}..{before['check_out']} {before['room_type_id']} -> {after['check_in']}..{after['check_out']} {after['room_type_id']}, total {before['total_cents']} -> {after['total_cents']}"
    for one in followed:
        summary += f"; {one['request_id']} {one['category']} " + (f"moved {one['was']} -> {one['now']}" if one["now"] else f"cancelled ({one['reason']})")
    db.execute("INSERT INTO reservation_changes (change_id, reservation_id, kind, request_key, quote_id, summary, before_json, after_json, created_at) VALUES (?, ?, 'modify', ?, ?, ?, ?, ?, ?)",
               [cid, res["reservation_id"], key, q["quote_id"], summary, json.dumps(before), json.dumps(after), _iso(now)])
    if f and f["fault_type"] == "timeout_after_commit":
        raise _kept(ToolError("The reservation system timed out before answering; the change may or may not have been saved. Read the reservation back before doing anything else.", category="timeout_unknown_outcome"))
    out = {"modified": True, "idempotent": False, "change_id": cid, "reservation": after, "difference_cents": q["difference_cents"], "currency": "USD", "requests": followed}
    if any(one["status"] == "cancelled" for one in followed):
        out["note"] = "A request on the old dates could not follow the stay and was cancelled (see requests): tell the guest, and book another time if they want one."
    return out
